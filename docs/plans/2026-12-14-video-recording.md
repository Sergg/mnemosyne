# Запись видео встреч и ключевые кадры (ТЗ)

Дата: 2026-12-14. Статус: реализовано (этапы 1–3, Mac и автопредложения кадров из этапа 4; не выпущено),
решения и отклонения в §15.

## 1. Цель

Вместе со звуком каждой встречи записывать видео экрана. Источник выбирается: **одно окно**, **один экран
(монитор)** или **все мониторы**. Во время встречи и после неё можно помечать **ключевые кадры**: они
распознаются отдельно (текст на кадре и описание) и попадают в саммари. Видео и кадры хранятся вместе со
звуком и подчиняются тем же правилам: части встречи, шифрование, восстановление после сбоя, удаление и
сроки хранения, записи (records). При выгрузке в Obsidian файл видео **копируется** в хранилище, а ключевые
кадры встраиваются в заметку как картинки.

Не входит в задачу:
- запись веб-камеры;
- видео в библиотечной синхронизации, публикациях, гостевых заметках, при шаринге людям и в team-хостинге
  (см. §9);
- Windows;
- монтаж видео;
- распознавание лиц и людей на видео.

## 2. Что есть сейчас (анализ кода)

| Область | Как устроено сейчас | Что из этого следует для видео |
|---|---|---|
| Захват звука | `backend/mnemosyne/audio/capture.py`: на каждое устройство свой процесс `pw-record` (на Mac сайдкар `mnemosyne-capture record`). Он пишет растущий WAV `<rec>_device_<id>.wav` в `recordings/<session>/`. Процесс описывает `RecordingProcess`, всю запись `RecordingSession` | Видео пишется так же: отдельный процесс-рекордер и растущий файл, который переживает падение. Рекордер добавляется в `RecordingSession` рядом с аудио, а не в отдельную подсистему |
| Жизненный цикл | `api/routes/audio.py`: `_start` → `begin_recording` (манифест, `active_recordings`, live-job, copilot) → `stop_active` (мгновенный стоп) → job `finish` (`_finish_recording`: Opus, сведение, `add_part`, `seal_session_audio`, transcribe). `restart` сохраняет часть и пишет следующую | Видео стартует и останавливается в этих же точках. Финализация видео (ремукс) делается шагом внутри `finish`, а не отдельным потоком |
| Части встречи | `services/parts.py`: `Recording.part`/`offset`. Аудио частей склеивается в общий таймлайн (`add_part`, `join`) | Видео частей **не склеивается** (это перекодирование гигабайт). Каждая часть хранит свои видеосегменты со смещением на общем таймлайне встречи (§6.3) |
| Восстановление | `services/recovery.py`: `recording-<rec>.json` на каждую запись, `repair_wav`, `stop_orphan_recorders`, `recover_session` при старте | В манифест добавляются видеотреки. Контейнер выбирается такой, чтобы оборванный файл оставался читаемым (fragmented MP4) (§6.2) |
| Шифрование | `storage/crypto.py`: `.enc` (AES-GCM чанками), `plaintext()`. `seal_session_audio()` после записи. Воспроизведение через `encrypted_response` с поддержкой range | Видео шифруется тем же `seal_session_audio` (расширить до «медиа встречи»). Перемотка зашифрованного видео уже работает через range |
| Воспроизведение | `GET /api/audio/file/{id}` (range, прокси для чужих). `AudioPlayer.svelte` | Нужен `GET /api/video/file/{id}?segment=` и плеер, синхронный с транскриптом |
| Хранилище | `StorageService.delete_audio` (через `seal_erasure`) удаляет всю папку `recordings/<id>`. `audio_retention_days` | Видео удаляется вместе с аудио. Отдельно нужны «удалить только видео» и свой срок хранения (видео в 10–50 раз тяжелее) |
| Записи (records v2) | `storage/records.py`: манифест хранит SHA-256 плейнтекста каждого аудиофайла (`audio`) и `erased` | Видео и кадры входят в манифест (`video`, `keyframes`). Формат меняется, нужна регенерация векторов (§9.4) |
| Закладки | `routes/bookmarks.py`, `Bookmark(at, note)`, `mnemosyne --mark`, трей. Саммари даёт им вес (`copilot.bookmark_hint` в `pipeline.py`) | Ключевой кадр — та же закладка с картинкой: переиспользуются UX, горячие клавиши и подсказка в саммари (§7) |
| Картинки в заметках | `services/notes_media.py`: WebP/JPEG, sha, лимиты, проверка magic. Obsidian копирует их в `attachments/` | Кадры хранятся и выгружаются тем же способом (WebP, sha, `attachments/`) |
| LLM | `summarization/provider.py`: только текст (`complete(system, user)`) | Описание кадров требует **vision**-расширения протокола (§7.4). Без vision-модели работает только OCR |
| Браузерный рекордер | `src/lib/app/browser-capture.ts` уже вызывает `getDisplayMedia({video:true})`, но сразу гасит видео | Для team-сервера в браузере видео можно писать через MediaRecorder (этап 5, по желанию) |
| Mac | сайдкар `capture/` (Rust, Core Audio), подписан стабильным сертификатом, macOS 15.4+ | На Mac видео пишется через ScreenCaptureKit в этом же сайдкаре. TCC «Запись экрана» переживает обновления благодаря стабильной подписи |
| Машина разработчика | Ubuntu GNOME, Wayland. Есть ffmpeg (h264_nvenc/vaapi, libx264, VP9, AV1), GStreamer с `pipewiresrc`, `tesseract` | На Wayland захват возможен только через xdg-desktop-portal ScreenCast. ffmpeg-грабберы (`x11grab`, `kmsgrab`) на Wayland не годятся |

## 3. Пользовательские сценарии

1. **Разовая запись с видео.** В панели записи переключатель «Видео: выкл / окно / экран / все мониторы».
   «Начать» → системный диалог выбора (портал на Linux, наш список на Mac) → идут звук и видео. В
   `RecordingPill` значок видео и имя источника.
2. **Видео по умолчанию для каждого звонка.** Настройка `video_default` (выкл | окно | экран | все
   мониторы) и «запомнить выбор». Источник выбирается один раз, потом переиспользуется без диалога
   (restore token портала, id окна или дисплея на Mac). Это работает и для автозаписи (`auto-record`): если
   запомненный источник недоступен (окно закрыто), встреча пишется без видео, а пользователь видит
   неблокирующее уведомление «Видео не записывается — выбрать источник».
3. **Смена источника во время встречи.** Кнопка «Сменить источник видео»: текущий видеосегмент
   закрывается, открывается новый. Звук не прерывается.
4. **Окно закрыли или монитор отключили.** Видеосегмент закрывается, звук продолжается. Предлагается
   выбрать другой источник. В истории встречи запись `video_source_lost`.
5. **Ключевой кадр.** Горячая клавиша, кнопка «Кадр» в `RecordingPill`, пункт трея и `mnemosyne --keyframe`
   делают снимок текущего кадра с необязательной подписью. После записи можно отметить кадр на любой
   секунде видео из плеера или со строки транскрипта.
6. **После встречи.** Во вкладке встречи плеер видео синхронизирован с транскриптом: клик по строке
   перематывает. Лента ключевых кадров с распознанным текстом и описанием. Саммари с разделом о том, что
   показывали.
7. **Obsidian.** Выгрузка копирует видео в `attachments/` (по настройке), кадры встраиваются картинками со
   ссылками на время.
8. **Место на диске.** Отчёт хранилища показывает видео отдельно. Есть «Удалить видео, оставить звук» и
   срок хранения видео.

## 4. Функциональные требования

### 4.1 Источники
- **Окно**: одно окно приложения.
- **Экран**: один монитор.
- **Все мониторы**: все подключённые мониторы сводятся в **один видеофайл** с раскладкой по их реальной
  геометрии (позиции из портала или CGDisplayBounds). Ширина ограничена `video_max_width` (по умолчанию
  3840) с пропорциональным уменьшением.
- Курсор пишется (`video_cursor`, по умолчанию вкл).
- Окно самого Mnemosyne в выборе окон доступно, но в режиме «экран» не исключается (портал этого не умеет,
  поведение платформ должно совпадать).

### 4.2 Параметры записи (настройки, все с умолчаниями)

| Настройка | Умолчание | Смысл |
|---|---|---|
| `video_default` | `off` | `off` \| `window` \| `monitor` \| `all_monitors` |
| `video_remember_source` | `true` | переиспользовать выбор (restore token / id) |
| `video_fps` | `10` | 5 / 10 / 15 / 30. Для слайдов и экрана 10 достаточно |
| `video_max_width` | `1920` (один монитор), `3840` (все) | уменьшение до этой ширины |
| `video_quality` | `balanced` | `small` / `balanced` / `sharp` → битрейт и CRF, см. §6.4 |
| `video_encoder` | `auto` | `auto` \| `nvenc` \| `vaapi` \| `software` \| `videotoolbox` |
| `video_cursor` | `true` | |
| `video_retention_days` | `0` | 0 = как аудио. Иначе видео удаляется раньше звука |
| `keyframe_ocr` | `true` | распознавать текст на кадрах |
| `keyframe_describe` | `auto` | описание vision-моделью: `auto` (если есть подходящая) \| `off` |
| `keyframe_auto_suggest` | `false` | предлагать кадры при смене слайда (§7.2), этап 4 |
| `obsidian_export_video` | `false` | копировать видео в хранилище Obsidian |
| `obsidian_export_keyframes` | `true` | встраивать ключевые кадры в заметку |

Это личные настройки: добавить их в `PERSONAL_SETTINGS`. На выделенном team-сервере видео выключено (§9.3).

### 4.3 Поведение записи
- Видео стартует в `begin_recording` **после** аудио. Если видео не стартовало (отказ в диалоге, нет
  портала, нет прав), запись звука продолжается, ответ `StartRecordingResponse` содержит
  `video: {state: "failed", reason}`, UI показывает причину. Видео никогда не мешает звуку.
- Стоп мгновенный (как сейчас): `stop_capture` гасит и видеорекордер (SIGTERM, затем корректное закрытие
  фрагмента, через 5 с SIGKILL).
- `restart` пересоздаёт видео с тем же источником (restore token).
- Автостоп по тишине (`silence_watch`) обрезает и видео: `keep_seconds` применяется при ремуксе (`-t`).
- Согласие (`require_consent`): если видео включено, текст согласия в UI упоминает запись экрана, а в
  `history` `consent` пишется `video=true`.
- Пока пишется видео, держится sleep-inhibitor (он и так держится на время записи).

### 4.4 Воспроизведение
- `VideoPlayer.svelte` во вкладке встречи (над транскриптом или вкладкой «Видео»). Он синхронизирован с
  `AudioPlayer`: один общий таймлайн встречи, видео ведомое. Где сегмента нет, показывается заглушка «Видео
  не записывалось».
- Клик по строке транскрипта, по закладке или по кадру перематывает оба плеера.
- Переключатель сегментов, если их несколько в одной части (смена источника).

## 5. Архитектура захвата

### 5.1 Принцип
Видео пишет **внешний процесс-рекордер** с тем же контрактом, что у `pw-record` и `mnemosyne-capture
record`: запуск командой, растущий файл, SIGTERM = корректный конец, код выхода, строки событий в лог.
Бэкенд не тянет GStreamer или ScreenCaptureKit в Python: так сохраняется правило «API стартует без тяжёлых
зависимостей», а падение кодировщика не роняет бэкенд.

Рекордер — новая подкоманда сайдкара **`mnemosyne-capture screen`** (крейт `capture/`, он уже
кроссплатформенный и уже собирается `scripts/build-all.sh` → `build-capture.sh`). На Linux он сейчас не
используется для звука, и это не меняется.

```
mnemosyne-capture screen pick   --kind window|monitor|all [--restore <token>]
        → JSON: {streams:[{node_id|display_id|window_id, x,y,w,h, name}], restore_token, kind}
mnemosyne-capture screen record --kind ... (--restore <token> | --display <id>... | --window <id>)
        --fps 10 --max-width 1920 --encoder auto --quality balanced [--cursor] --log <file>
        <out.mp4>
        stdin-команды:  snap <path.webp> [quality]   — снимок текущего кадра (ключевой кадр)
                        stop                         — то же, что SIGTERM
        события (строки JSON в --log и stdout):
          {"ev":"started","t_first_frame":<unix_ns>,"w":..,"h":..,"encoder":"nvenc"}
          {"ev":"snap","path":..,"t":<unix_ns>}
          {"ev":"source_lost","why":"window_closed|monitor_removed|portal_closed|permission"}
          {"ev":"stopped","frames":N,"dropped":M}
mnemosyne-capture screen doctor  → JSON: portal (версия ScreenCast, типы источников, persist_mode),
        кодировщики (nvenc/vaapi/x264/videotoolbox), gst-плагины, права (TCC)
mnemosyne-capture screen record --fake bars ...  → тестовый источник (как record --fake tone)
```

Коды выхода: 0 — корректный конец; 1 — источник пропал или кодировщик упал; 2 — не поддерживается или
нет прав; 3 — пользователь отменил выбор.

### 5.2 Linux
- **Выбор источника**: xdg-desktop-portal `org.freedesktop.portal.ScreenCast` через крейт `ashpd`:
  `CreateSession` → `SelectSources(types = WINDOW | MONITOR, multiple = (kind == all), cursor_mode =
  EMBEDDED, persist_mode = 2)` → `Start` → `OpenPipeWireRemote` (fd). Диалог выбора рисует сам GNOME или
  KDE. Наш UI только говорит, что сейчас откроется системное окно.
- **Restore token** (ScreenCast v4+) сохраняется в `<data_dir>/video_sources.json` под ключом вида источника.
  Повторный старт идёт без диалога. Если токен отклонён, показывается диалог (в автозаписи — уведомление,
  без диалога, §3.2).
- **Сессия портала живёт в процессе `record`**: `pick` отдельной командой нужен только для «выбрать
  заранее» в настройках. При старте записи `record` сам делает Select/Start с токеном. Причина: fd PipeWire
  и сессия портала привязаны к D-Bus-соединению процесса, передать их между процессами нельзя.
- **Конвейер** (gstreamer-rs): `pipewiresrc fd=<fd> path=<node>` → `videoconvert`/`videoscale`/`videorate`
  → (для `all`: `compositor` с позициями потоков) → кодировщик → `mp4mux fragment-duration=2000` (fMP4)
  → файл.
- **Кодировщик** `auto`: `nvh264enc` (NVIDIA), иначе `vah264enc`/`vaapih264enc`, иначе `x264enc
  speed-preset=veryfast tune=stillimage`. Выбранный пишется в событие `started` и в историю.
- **X11-сессия**: портал GNOME работает и под X11, поэтому путь тот же. Если портала нет (голые WM),
  `doctor` возвращает `portal: false`, а UI предлагает только «экран» и «все мониторы» через `ximagesrc`.
  «Окно» без портала на X11 — вне объёма v1.
- **Зависимости**: системный GStreamer (≥ 1.22) и плагины `pipewire`, `good`, `bad`, `ugly` (x264) или
  `va`/`nvcodec`. AppImage не должен подмешивать свой GStreamer: `lib.rs` уже чистит `LD_LIBRARY_PATH`,
  `GST_*` перед бэкендом, сайдкар наследует чистое окружение. Нехватку плагинов `doctor` называет по именам
  пакетов (Fedora или Ubuntu).
- **Flatpak**: портал работает из песочницы. Проверить `--talk-name` не нужно, ScreenCast идёт через
  document portal. Сайдкар собирается в манифесте.

### 5.3 macOS
- **ScreenCaptureKit** (macOS 15.4+, как минимум приложения): `SCShareableContent` → список дисплеев и окон
  для **нашего** выбора (`screen pick --list` отдаёт JSON с миниатюрами, UI рисует сетку). Альтернатива —
  системный `SCContentSharingPicker` (выбрать на спайке, §12.1).
- Окно: `SCContentFilter(desktopIndependentWindow:)`. Монитор: `SCContentFilter(display:excludingWindows:[])`.
  Все мониторы: по `SCStream` на дисплей, сведение через Core Image/Metal в один буфер по
  `CGDisplayBounds`.
- Кодирование: VideoToolbox H.264 через `AVAssetWriter`, `movieFragmentInterval = 2 s` (фрагментированный
  MOV/MP4, переживает обрыв).
- Права: TCC «Запись экрана». Подпись уже стабильная (`Mnemosyne Test Signing`), поэтому разрешение
  переживает обновления. Если разрешения нет, `doctor` и код выхода 2 → UI с кнопкой «Открыть настройки
  конфиденциальности» (`x-apple.systempreferences:...ScreenCapture`). Строки `NSScreenCaptureUsageDescription`
  в Info.plist.
- Запомненный источник: `display_id` / `window_id` + `bundle_id` + заголовок окна (id окна не переживает
  перезапуск приложения: искать по bundle id и заголовку).

### 5.4 Бэкенд
- Новый модуль `backend/mnemosyne/audio/video.py` (рядом с `capture.py`, потому что живёт в том же
  `RecordingSession`):
  - `VideoSource` (kind, restore_token | display_ids | window_ref, label);
  - `VideoProcess` (процесс, путь, сегмент, `t_first_frame`, stdin для `snap`, состояние);
  - `start_video(recording, source, settings)`, `stop_video(...)`, `snap(recording, path)`, `doctor()`;
  - `finalize_video(path, keep_seconds)` → ремукс в обычный MP4 с `+faststart` (`ffmpeg -c copy`), **без
    перекодирования**.
- `RecordingSession` получает `video: VideoProcess | None` и `video_segments: list[...]`.
- `begin_recording` после аудио вызывает `start_video`, если запрошено. `stop_capture` гасит и видео.
  `_finish_recording` после сведения аудио делает ремукс сегментов, `add_part` записывает их в сессию.
  `seal_session_audio` (переименовать в `seal_session_media`, старое имя оставить алиасом) шифрует и их.
- Отслеживание `source_lost`: задача-наблюдатель за stdout рекордера. Событие шины `video_state`
  `{session_id, state: recording|lost|failed|stopped, reason, source_label}` идёт в WebSocket, а в историю
  `video_source_lost`.
- **Синхронизация со звуком** (§6.3): бэкенд запоминает `audio_started_at` (unix time сразу после spawn
  аудиорекордеров, уже есть `recording.started_at`). Рекордер сообщает `t_first_frame`. Смещение сегмента
  в части `= t_first_frame − started_at`. Допуск рассинхронизации ≤ 250 мс, проверяется тестом (§11).

## 6. Данные и хранение

### 6.1 Модель
```python
class VideoSegment(ApiModel):          # models/session.py, рядом с Recording
    id: str                             # 8 hex
    part: int                           # часть встречи
    start: float                        # секунды от начала ЧАСТИ (по звуку)
    offset: float                       # = part offset + start: место на таймлайне встречи
    duration: float
    kind: Literal["window", "monitor", "all_monitors"]
    label: str                          # "Firefox — Zoom", "DP-1", "2 монитора"
    width: int; height: int; fps: float
    codec: str                          # "h264"
    path: str                           # recordings/<id>/video-<part>-<seg>.mp4[.enc]
    size: int

class Keyframe(ApiModel):
    id: str                             # 8 hex
    at: float                           # секунды на таймлайне встречи
    segment_id: str | None              # из какого видео (None: импортированная картинка, этап 4)
    note: str = ""                      # подпись пользователя
    origin: Literal["manual", "bookmark", "suggested", "accepted"]
    image: str                          # "<sha256>.webp@<w>x<h>", файл в recordings/<id>/keyframes/
    ocr_text: str | None = None
    description: str | None = None      # от vision-модели
    recognized_with: str | None = None  # "tesseract 5.3", "ollama/qwen2.5vl:7b"
    created_at: datetime; created_by: str = ""
```
- `Session.video_segments: list[VideoSegment]` и `Session.keyframes: list[Keyframe]` — колонки JSON в
  `sessions` (как `recordings` и `bookmarks`) плюс миграция схемы.
- `SessionStatus` не меняется. Статус видео смотрится по `video_segments` и событию `video_state`.
- После изменения моделей выполнить `pnpm gen:api`.

### 6.2 Файлы и устойчивость
- Во время записи: `recordings/<id>/<rec>_video_<seg>.mp4` (fMP4, фрагмент 2 с). Обрыв теряет не больше
  ~2 с.
- Манифест `recording-<rec>.json` получает `video: [{seg, file, kind, label, t_first_frame}]`.
  `recover_session`: останавливает осиротевший видеорекордер (`stop_orphan_recorders` расширить на
  `mnemosyne-capture screen`), обрезает хвост до последнего целого фрагмента (`ffmpeg -c copy` сам
  отбросит битый), делает ремукс и добавляет сегмент.
- После `finish`: `video-<part>-<seg>.mp4` (обычный MP4, faststart), затем `.enc`, если включено
  шифрование.
- Ключевые кадры: `recordings/<id>/keyframes/<sha>.webp`(.enc), WebP, длинная сторона ≤ 2560, качество 90.
  Сжимается так, чтобы текст оставался читаемым для OCR.
- Бэкап (`services/backup.py`) берёт `.mp4`/`.enc` и `keyframes/`. Растущие `_video_*.mp4` не берёт, как
  сейчас WAV. Добавить настройку `backup_include_video` (по умолчанию `false`: бэкапы раздуются).

### 6.3 Таймлайн
- Звук остаётся главным таймлайном. Видео привязано к нему смещением `offset`.
- Части не склеиваются. Плеер по времени `t` находит сегмент с `offset ≤ t < offset + duration` и ставит
  `video.currentTime = t − offset`.
- `combine` (объединение встреч) переносит сегменты и кадры со сдвигом смещений, как переносит `recordings`.

### 6.4 Объём и производительность (целевые цифры, проверить на спайке)

| Профиль | 1 монитор 1080p, 10 fps | 2×1440p → 3840, 10 fps |
|---|---|---|
| `small` | ~150–300 МБ/ч | ~300–500 МБ/ч |
| `balanced` | ~300–600 МБ/ч | ~600 МБ–1 ГБ/ч |
| `sharp` | ~0,8–1,5 ГБ/ч | ~1,5–3 ГБ/ч |

- Нагрузка: с аппаратным кодировщиком ≤ 5 % CPU одного ядра; с программным x264 veryfast при 10 fps ≤ 1
  ядра. RAM рекордера ≤ 300 МБ. Машина разработчика ограничена по памяти и CPU (см. CLAUDE.md), поэтому
  это жёсткие пределы. Плюс показатель `dropped` в событии `stopped` и в истории.
- Перед стартом: если свободного места меньше `2 × ожидаемый объём часа`, предупредить. Если меньше 1 ГБ,
  писать без видео (звук важнее).

### 6.5 Кодек и воспроизведение
- H.264 (High, yuv420p) в MP4 на обеих платформах: аппаратное кодирование везде, Obsidian и WebKit на Mac
  воспроизводят нативно.
- **Риск Linux**: WebKitGTK декодирует H.264 через GStreamer. На Fedora без `openh264`/`gst-libav` видео не
  воспроизведётся. Нужен `doctor`-чек декодера и fallback: `GET /api/video/file/...?transcode=vp9` отдаёт
  поток, перекодированный ffmpeg на лету, или разовая фоновая конвертация в WebM VP9 по кнопке. Решение
  принять на спайке (§12.1).

## 7. Ключевые кадры

### 7.1 Создание
- **Во время записи**: `POST /api/sessions/{id}/keyframes` без `at` → бэкенд шлёт рекордеру `snap
  <tmp.webp>`. Снимок берётся из последнего кадра конвейера: мгновенно и в полном качестве, без
  декодирования файла. Ответ содержит `Keyframe` с картинкой.
- Горячая клавиша (глобальная, рядом с `--mark`): `mnemosyne --keyframe [--note "..."]`, пункт трея
  «Ключевой кадр», кнопка в `RecordingPill`, Ctrl+K «Ключевой кадр».
- **Закладка во время записи с видео** (настройка `bookmark_snaps_frame`, по умолчанию `true`) тоже делает
  кадр (`origin = "bookmark"`), чтобы пользователь не выбирал между двумя кнопками.
- **После записи**: в плеере «Отметить этот кадр» → кадр извлекается из видео (`ffmpeg -ss t -frames:v 1`
  через `plaintext()`), а также со строки транскрипта: «Кадр в этот момент».
- Редактирование подписи, удаление (с перерасчётом распознавания не связано), перенос времени ±.

### 7.2 Автопредложения (этап 4, `keyframe_auto_suggest`)
- После `finish` job `keyframe_suggest` ищет смены сцены (`ffmpeg select='gt(scene,0.3)'` на 1 fps,
  перцептивный хеш для отсева дублей) → `origin = "suggested"`. UI показывает их серыми с кнопками
  «Принять» и «Скрыть». В саммари идут **только** `manual`, `bookmark` и `accepted`.

### 7.3 Распознавание (job `keyframes`)
- Запускается после `finish` (если есть кадры) и при добавлении или изменении кадра после записи. В
  цепочке `transcribe → keyframes → summarize` саммари ждёт распознавания, не дольше
  `keyframes_timeout` (5 мин), после этого идёт без него.
- **OCR** (`keyframe_ocr`):
  - Вариант A: `rapidocr-onnxruntime` (ONNX, без torch, в extra `onnx`, модели скачиваются через
    `services/downloads.py` с pinned SHA-256, как у onnx-диаризатора). Ru+En.
  - Вариант B: системный `tesseract` (есть на машине, но не везде, на Mac нужен brew).
  - Рекомендация: A, а B как fallback, если A не установлен. Решение на спайке по качеству на скриншотах
    слайдов и кода.
- **Описание** (`keyframe_describe`): vision-модель, §7.4. Промпт: «Опиши, что показано на экране во время
  встречи: тип (слайд, документ, код, таблица, дашборд), заголовок, ключевые цифры и утверждения. Не
  выдумывай. Учитывай распознанный текст: <ocr>». Ответ ≤ 120 слов.
- Результат пишется в `Keyframe.ocr_text` / `description` / `recognized_with` через `_touch` (records,
  sync_seq).
- Приватность: для встреч `local_only` облачные vision-провайдеры запрещены (как для текстового LLM). OCR-текст
  проходит через ту же редакцию (`summarization/privacy.py`), что и транскрипт, перед отправкой в любой
  облачный провайдер.

### 7.4 Vision в провайдерах
- В `SummarizationProvider` добавить необязательный метод
  `async def complete_vision(system, user, images: list[bytes], model, think=False) -> str` и свойство
  `vision_models() -> list[str]` (или флаг на модель). Провайдеры без поддержки его не реализуют. Проверка
  через `hasattr` или `Protocol` с `runtime_checkable`.
- Реализации: Ollama (`images` в `/api/chat`), vLLM/OpenAI-совместимые (`image_url` data-URI),
  OpenAI, Anthropic (`image` content block), `peer:` (одолжить vision-модель у синк-пира, через
  `peer_compute`, отдельный путь `POST /api/compute/vision`). Встроенный `local` (llama.cpp) — этап 5 (нужен
  mmproj GGUF).
- Настройка `vision_model` (`<provider>/<model>`, пусто = автоматически первая доступная vision-модель того же
  провайдера, что саммари; нет — только OCR).

### 7.5 Ключевые кадры в саммари
- В `pipeline.py` рядом с `bookmark_hint` добавить `keyframe_hint(session)`: блок «Что показывали на экране»
  по каждому кадру: `[mm:ss] подпись — описание — текст (обрезан до 600 символов)`. Общий лимит блока
  `keyframes_prompt_chars` (8000). Для map-reduce кадр попадает в тот чанк, куда попадает его время.
- `SummaryData` получает `screens: list[ScreenItem]` (`keyframe_id`, `title`, `takeaway`). Модель указывает,
  какие кадры важны и что из них следует. Промпт в `summarization/prompts.py` просит ссылаться на кадры по
  id. Решения, вопросы и action items могут иметь `keyframe_id` (как `decision_at`).
- `summary_doc` (merge с ручными правками) получает блок `screens` с собственными id (§ «Summary as a
  document» в CLAUDE.md), иначе пересаммаризация затрёт правки.
- Копилот (live) во время записи получает OCR и описание только что сделанного кадра (кадр распознаётся
  сразу, а не после стопа), если копилот включён.

## 8. API (новое и изменения)

| Метод | Путь | Что делает |
|---|---|---|
| POST | `/api/audio/start` | + `video: {kind, remember?: bool, source_id?: str} \| null` |
| — | `StartRecordingResponse` | + `video: {state, reason?, label?}` |
| POST | `/api/audio/video/{session_id}/switch` | сменить источник во время записи (новый сегмент) |
| POST | `/api/audio/video/{session_id}/stop` | остановить только видео |
| GET | `/api/video/sources` | (Mac) список дисплеев и окон с миниатюрами. (Linux) `{portal: true}` |
| GET | `/api/video/doctor` | возможности: портал, кодировщики, декодер, права |
| GET/DELETE | `/api/video/remembered` | запомненные источники, забыть |
| GET | `/api/video/file/{session_id}?segment=` | поток видео, range, `.enc` через `encrypted_response` |
| DELETE | `/api/sessions/{id}/video` | удалить только видео (через `seal_erasure`, лог удаления) |
| GET/POST | `/api/sessions/{id}/keyframes` | список и создание (`at` нет = сейчас, во время записи) |
| PATCH/DELETE | `/api/sessions/{id}/keyframes/{kid}` | подпись, время, принять предложение, удалить |
| GET | `/api/sessions/{id}/keyframes/{kid}/image` | картинка (проверка sha и magic) |
| POST | `/api/sessions/{id}/keyframes/recognize` | перераспознать (job `keyframes`) |
| WS | события | `video_state`, `keyframes` (`{session_id}`), прогресс job `keyframes` |

Все маршруты чтения идут через `repo.read_scope()` / `_sees`: добавить их в список известных читателей в
`test_hosting_visibility.py`. Запись — через `repo._check_write`. Новые WS-события — в `TEAM_EVENTS`, если
они без сессии (у этих сессия есть). CLI: `mnemosyne --keyframe` в `lib.rs` (single-instance) →
`POST .../keyframes`. В `docs/api-reference.md` добавить раздел «Video and keyframes».

## 9. Взаимодействие с остальными функциями

### 9.1 Что видео делает и чего не делает
- **Библиотечная синхронизация**: видео не путешествует (как аудио: оно на машине-origin). Метаданные
  `video_segments` (без пути) и `keyframes` **путешествуют** в `SyncSession`. Картинки кадров
  путешествуют как `SyncSession.media` (переиспользовать путь `notes_media`: `GET /api/sync/media/...`),
  потому что они маленькие и нужны саммари на любой машине. Воспроизведение видео на другой машине
  стримится с origin (как аудио, `_proxy_audio` → `_proxy_video`).
- **Шаринг людям (phase 8)**: в v1 видео не шарится. Кадры — отдельная галочка «ключевые кадры» в
  `SharedMeeting` (по умолчанию выкл).
- **Публикации**: в v1 видео нет. Ключевые кадры можно выбрать как картинки (`PublicationSelection.keyframes`,
  null = никаких), блобы как у `image`. Через ту же `Redaction`. OCR-текст в манифест **не идёт** (может
  содержать то, что скрыто редакцией).
- **Гостевые заметки**: нет.
- **Team**: на выделенном team-сервере видео не записывается (рекордер в браузере — этап 5). У участника
  команды (`team_move`) видео переезжает к хосту вместе с аудио в hand-off v2 (`transcribed`), если
  хост принимает видео (`allow_video`, по умолчанию `true` на хостинге). Иначе видео остаётся у участника
  и это видно.
- **Ноутбук «uses my main computer» (satellite)**: в v1 видео не стримится на main. Ноутбук пишет видео
  локально и отправляет файлом при hand-off (`PUT` в scratch, как `peer_transcribe`), этап 5.
- **Peer compute**: распознавание кадров можно одолжить (vision у пира).
- **Объединение встреч, части, recovery, restart**: §6.2–6.3.

### 9.2 Удаление и сроки
- `delete_audio` удаляет и видео (папка целиком). Новый `delete_video` удаляет только `video-*` и
  `_video_*`, кадры оставляет. Оба идут через `seal_erasure` и лог удалений.
- `video_retention_days` применяется в той же задаче, что `audio_retention_days`. Legal hold держит и видео.
- Отчёт хранилища (`StorageService`) разделяет аудио, видео и кадры.
- Нарративы (narration) не затрагиваются.

### 9.3 Политики
- `require_consent`: §4.3.
- Записи (records): §9.4.
- Встречи `shared_from` (чужие) — видео нет, кадры только на просмотр.

### 9.4 Records
- Манифест v2 получает `video` (как `audio`: имя без `.enc` → sha256 плейнтекста и размер) и часть
  `keyframes` (дайджест JSON кадров без картинок плюс sha картинок). Это меняет дайджесты →
  **регенерировать** `backend/tests/vectors/records_v2.json` намеренно (`scripts/make_records_vectors.py`);
  старые печати должны продолжать проверяться (новые поля необязательны). `test_record_sealer.py`: добавить
  пути записи кадров (`_touch`).
- Экспорт записи (zip) получает `keyframes/` и `keyframes.json`, видео по галочке (большое).
- `mnemosyne-backend records verify` проверяет и видео.

## 10. Obsidian

- `obsidian_export_video = true`: при экспорте **копируются** (`shutil.copy2`, через `plaintext()` при
  шифровании) файлы `video-<part>-<seg>.mp4` в `<vault>/<attachments>/<meeting-slug>-video-<n>.mp4`. В
  заметку добавляется раздел «Видео» с `![[…mp4]]` (Obsidian воспроизводит MP4) и подписью «Часть N,
  источник, длительность».
  - Повторный экспорт не копирует заново, если размер и mtime совпадают (или sha, записанный в
    `vault_notes`).
  - Предупреждение в настройке: при включённом шифровании видео в хранилище Obsidian **не зашифровано**.
  - Удаление видео во встрече **не удаляет** копию в хранилище (как сейчас с картинками). Это фиксируется в
    документации.
- `obsidian_export_keyframes = true`: кадры копируются в `attachments/` (как картинки заметок, по sha).
  Раздел «Ключевые кадры» содержит `![[kf.webp]]`, время `[mm:ss]`, подпись, описание и (свёрнуто,
  `> [!note]- Текст на экране`) OCR. Саммари со ссылками на кадры ставит `![[…]]` рядом с пунктом.
- Только заметки с нашим маркером frontmatter переписываются (существующее правило). Разделы видео и кадров
  — генерируемые, вырезаются из текстового merge (как разделы саммари в `note_parse`).

## 11. Тесты

- **Сайдкар** (`cargo test` в `capture/`): fake-источник `--fake bars`, корректный fMP4 при SIGTERM и при
  SIGKILL (файл читается до последнего фрагмента), `snap` во время записи, событие `started` с
  `t_first_frame`, коды выхода. Портал и ScreenCaptureKit — только ручные или CI-smoke тесты.
- **Бэкенд** (pytest, без GPU и сети): `tests/fakes.py` → `FakeVideoRecorder` (стоп-процесс, пишет
  маленький MP4 из фикстуры или вызывает `ffmpeg -f lavfi testsrc`, если ffmpeg есть, иначе пропуск). Тесты:
  старт с видео и отказ видео не ломает звук; stop / finish / ремукс / `add_part` / сегменты и смещения; смена
  источника; `source_lost`; recovery с оборванным fMP4; шифрование и range; `delete_video` / retention /
  `seal_erasure`; records (новые векторы, старые печати); keyframes CRUD, `snap`, извлечение из файла,
  распознавание с `FakeProvider` (vision) и fake-OCR; `keyframe_hint` в промпте; summary_doc `screens`;
  Obsidian-копия видео и кадров; синк метаданных и картинок кадров (`test_sync_*` через ASGITransport);
  видимость (`test_hosting_visibility.py`).
- **Синхронизация звука и видео**: fake-рекордер с известным `t_first_frame` → смещение сегмента в пределах
  250 мс. Ручной чек на реальной машине: щелчок + вспышка на экране.
- **Demo mode**: `demo` видеорекордер (готовый короткий MP4 в `mnemosyne/samples/`) и детерминированные OCR и
  описания. e2e `tests-e2e/video.spec.ts`: включить видео → стоп → плеер → кадр → саммари с разделом
  «На экране».
- **Vitest**: синхронизация плееров (поиск сегмента по времени, заглушки).
- **CI**: Linux smoke с headless-портала нет. Ограничиться `screen doctor` и `--fake`. Mac: в `smoke-macos.yml`
  `screen doctor` и fake. Реальная запись экрана — ручной чек-лист в `docs/video.md`.
- Локально запускать только отдельные файлы тестов (ограничения машины из CLAUDE.md).

## 12. Этапы

0. **Спайк (2–3 дня)**, решения письменно в этот документ:
   - портал + restore token на GNOME и KDE, `multiple` для всех мониторов, геометрия потоков;
   - gstreamer-rs конвейер, nvenc/vaapi/x264, CPU и RAM при 10 fps, размер часа;
   - воспроизведение H.264 в WebKitGTK на Ubuntu и Fedora (нужен ли VP9-fallback);
   - SCK на Mac: свой выбор или `SCContentSharingPicker`;
   - OCR: rapidocr или tesseract на 30 скриншотах (слайды ru/en, код, таблицы);
   - vision: Ollama qwen2.5-vl 7B/3B — качество и время на кадр.
1. **Linux-захват v1**: `screen record/doctor` (монитор, окно, все мониторы), `audio/video.py`,
   старт/стоп/finish/recovery/шифрование, `VideoSegment`, плеер, удаление и сроки, отчёт хранилища, история.
2. **Ключевые кадры v1**: `snap`, CRUD, извлечение из файла, OCR, `keyframe_hint`, `SummaryData.screens`,
   UI ленты, `--keyframe`, трей. Records и синк метаданных и картинок.
3. **Obsidian + vision**: копия видео, кадры в заметке, `complete_vision` в Ollama/vLLM/OpenAI/Anthropic,
   `vision_model`.
4. **Mac** (ScreenCaptureKit) и автопредложения кадров.
5. **По желанию**: браузерный рекордер (team-сервер, MediaRecorder), satellite-видео, `local` vision,
   публикация кадров, VP9-перекодирование.

Каждый этап завершается релизом, а в CLAUDE.md добавляется короткая запись (как для прошлых фаз).

## 13. Открытые вопросы (решить с заказчиком)

1. «Все мониторы»: один сведённый файл (предложено) или отдельный файл на монитор (полное качество, но
   плеер с переключением)?
2. Нужен ли звук внутри видеофайла (MP4 с дорожкой Opus/AAC), чтобы копия в Obsidian была самодостаточной?
   Предложение: **да, только для копии в Obsidian**. При экспорте ремукс с аудио части (`-c:v copy -c:a aac`),
   в хранилище Mnemosyne видео без звука, чтобы не дублировать звук.
3. Видео по умолчанию для каждого звонка: включать ли при автозаписи без явного подтверждения (приватность:
   на экране могут быть чужие данные)? Предложение: да, если пользователь сам выбрал `video_default` и
   запомнил источник.
4. Отправлять ли кадры в облачные vision-модели вообще (или только локальные) по умолчанию?
5. Лимит размера видео на встречу и поведение при нехватке места (§6.4) — устраивают ли пороги?

## 14. Риски

| Риск | Мера |
|---|---|
| H.264 не декодируется в WebKitGTK (Fedora) | `doctor`-чек и VP9-fallback (спайк) |
| Restore token не поддерживается или сбрасывается (старый портал, KDE-версии) | каждый раз диалог; в автозаписи — уведомление без видео |
| Нагрузка CPU/RAM при программном кодировании на слабых машинах | 10 fps, `small`, аппаратные кодировщики, предел в `doctor`, метрика `dropped` |
| Рассинхрон звука и видео | `t_first_frame` + тест 250 мс, ручная проверка |
| Объём диска | предупреждение, отдельный срок хранения видео, удаление только видео |
| Утечка данных с экрана (уведомления, пароли) | видео не путешествует, OCR-текст не идёт в публикации, редакция, облако выключено для `local_only` |
| NVIDIA + WebKit: заморозка окна (см. CLAUDE.md) при видео-плеере | проверить `<video>` под `WEBKIT_DISABLE_COMPOSITING_MODE=1`; при проблемах — плеер без аппаратного декодирования |
| GStreamer AppImage конфликтует с системным | сайдкар запускается с очищенным окружением (как бэкенд), `doctor` |

## 15. Решения и отклонения (2026-12-14)

Ответы заказчика на §13:
1. «Все мониторы» — **один** сведённый файл.
2. Звук внутри видео — только в копии для Obsidian: при экспорте ремукс с аудио части
   (`-c:v copy -c:a aac`); в хранилище Mnemosyne видео без звука.
3. Автозапись пишет видео **без вопроса**, если задан `video_default` (не `off`) и источник запомнен; иначе
   только звук.
4. Облачные vision-модели **разрешены**, кроме встреч `local_only`; OCR-текст перед любым облачным
   провайдером проходит ту же редакцию, что и транскрипт.

Отклонения от ТЗ:
- **Рекордер на Python**, `python -m mnemosyne.screen record|pick|doctor` (backend/mnemosyne/screen/), а не
  Rust-сайдкар `mnemosyne-capture screen`: портал ScreenCast через jeepney, кадры через `gst-launch-1.0
  pipewiresrc` (сырой I420), кодирование ffmpeg (nvenc / vaapi / libx264 / videotoolbox) во фрагментированный
  MP4. Причина: в системном GStreamer на машине разработки нет кодировщиков H.264, а в ffmpeg есть nvenc,
  vaapi и x264. Тесты и демо пишут тестовую картинку (`--fake bars`, `MNEMOSYNE_SCREEN_FAKE=1`).
- **Mac** — через ffmpeg avfoundation, а не ScreenCaptureKit: монитор и все мониторы; одно окно пока не
  поддерживается (рекордер отвечает кодом 2); «все мониторы» ставятся рядом по горизонтали, а не по
  CGDisplayBounds.
- **Картинки кадров** лежат в `<data_dir>/keyframes/<id>/`, а не в `recordings/`: удаление звука и видео их
  не трогает, они удаляются вместе со встречей.
- **Records**: файлы видео входят в карту `audio` манифеста v2 (`services/records.audio_files`), а кадры и
  метаданные видео попадают в часть `meta` (ключи `keyframes` / `video`) только когда они есть. Поэтому
  дайджесты старых встреч не изменились и `backend/tests/vectors/records_v2.json` не перегенерировался.
- **VP9-fallback не сделан**: `doctor` сообщает об отсутствующем декодере H.264 (`gstreamer1.0-libav` /
  `gstreamer1-plugin-openh264`).
- **Шаринг людям**: кадры — отдельная часть `ShareParts.frames` (по умолчанию выкл), метаданные в
  `SharedMeeting.frames`, картинки через `GET /api/share/media/…` (поле названо `frames`: тест схемы
  запрещает имена со словом «key»). Получатель видит кадры только для чтения.
- **Публикации**: `PublicationSelection.keyframes` (id кадров, `null` = никаких); кадры запечатываются как
  обычные `image`-блобы и перечисляются в аддитивном поле манифеста `frames: [{image, at, caption}]` (нет
  кадров — поля нет, FORMAT остаётся 1, векторы не менялись). Подпись — только заметка кадра; OCR и описание
  в манифест не идут. Вьюер показывает раздел «On screen»; старый вьюер его просто не покажет.
- **Автопредложения кадров** (§7.2) сделаны: job `keyframe_suggest` после `finish` при
  `keyframe_auto_suggest` (services/keyframe_suggest.py: сцены ffmpeg на 1 fps, dHash 9×8 против дублей, не
  больше 30 на встречу, `origin = "suggested"`).
- **`mnemosyne --keyframe [--note "…"]`** и пункт трея «Key frame» идут через UI, как `--mark` (событие
  `tray-action` = `keyframe`); заметку из `--note` оболочка держит до вызова команды `take_keyframe_note`,
  которую `handleRemoteAction('keyframe')` вызывает перед `takeKeyframe`.
- **Видео файлом к встрече** (добавлено после плана): запись звонка (Zoom, Meet, OBS…) кладётся рядом со
  звуком встречи (`PUT /api/sessions/{id}/video/attach`, тело = файл, без multipart; job `video_attach`,
  services/video_attach.py). Место на таймлайне: заданный `offset`, иначе по звуку (взаимная корреляция
  огибающих громкости 100 Гц; пик должен выделяться: ≥ 6σ над остальными сдвигами и ≥ 1,3× соседнего, иначе
  0). H.264 копируется, остальное перекодируется в H.264. Сегмент `kind = "file"`, сдвигается
  `PATCH /api/sessions/{id}/video/{segment}`. Импорт видеофайла (`/api/audio/import`) оставляет картинку
  сегментом своей части, а записью становится только звук (`.audio.mka`), без двойного хранения.

Не сделано (этап 5): встроенный `local` vision (llama.cpp + mmproj), браузерный рекордер (team-сервер),
видео с ноутбука «uses my main computer» (satellite).
