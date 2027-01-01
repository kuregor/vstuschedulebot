/* Mini App «Расписание». Поведение перенесено из макета Claude Design
   (ScheduleApp, вариант 2a): вкладки Расписание/Календарь/Настройки, фильтр
   недель, шторки пары и дня, режим преподавателя — кнопка в шапке.
   Данные приходят из /api/schedule и /api/teacher. */

const tg = window.Telegram?.WebApp;
const SOURCE_URL = "https://www.vstu.ru/student/raspisaniya/zanyatiy/";
const EXAMS_URL = "https://www.vstu.ru/student/raspisaniya/exam/";

const TYPES = {
  lek: { label: "Лекция", color: "var(--lek)", tint: "var(--lek-tint)" },
  sem: { label: "Практика", color: "var(--sem)", tint: "var(--sem-tint)" },
  lab: { label: "Лаба", color: "var(--lab)", tint: "var(--lab-tint)" },
  exam: { label: "Экзамен", color: "var(--exam)", tint: "var(--exam-tint)" },
};
const TYPE_ORDER = ["lek", "sem", "lab"];
const DOW = ["ПН", "ВТ", "СР", "ЧТ", "ПТ", "СБ", "ВС"];
const MONTHS_GEN = ["января", "февраля", "марта", "апреля", "мая", "июня",
  "июля", "августа", "сентября", "октября", "ноября", "декабря"];
const DOW_FULL = ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"];

const state = {
  tab: "list", filter: "both", data: null, lessons: new Map(), sheet: null,
  // Второй слой поверх шторки (напоминание): функция, которая его закрывает
  // без сохранения. Нужна кнопке «Назад» — она закрывает верхний слой.
  layer: null,
  // Экран настроек: каталог сайта и то, что в нём листают. busy — текст
  // загрузки, пока идёт выбор файла или группы: на это время повторный выбор
  // не открывается, а экран настроек показывает загрузку, кто бы его ни
  // перерисовал.
  settings: null, level: "", busy: "",
  // Выбор у каждого уровня свой: pick_* — группа, выбранная там последней, с её
  // факультетом и курсом ({faculty, url, id, name}); хранит бот, см. «личные
  // настройки». browse — что открыто на экране настроек прямо сейчас
  // ({faculty, url} по уровням), groups — группы уже открытых файлов по адресу.
  pick_bachelor: null, pick_master: null, browse: {}, groups: {},
  // Первая загрузка группы, когда показать нечего даже из кэша: pending —
  // запрос ещё идёт, failure — почему не вышло. Лежат в state, а не только
  // на экране: пока идёт запрос, экран перерисовывают и другие (пришли
  // настройки от бота), и показать он должен то же самое.
  pending: false, failure: "",
  // заметки: ключ «id пары|дата» -> {text, remind}
  notes: {},
  // Режим преподавателя: чьё расписание открыто вместо группы. Пусто — своя
  // группа. tdata/tlessons — то же, что data/lessons, но для преподавателя;
  // terror — почему его расписание не загрузилось. teachers — справочник
  // для шторки выбора, читается при первом её открытии.
  teacher: "", tdata: null, tlessons: new Map(), terror: "", teachers: null,
  // Экзамены: session — границы сессии с сервера (null — не выложена), exams —
  // ответ /api/exams с отметкой, чей он. mode — что выбрал человек: "lessons",
  // "exams" или "" — по календарю, см. examMode().
  session: null, exams: null, eerror: "", mode: "",
};

const $ = (id) => document.getElementById(id);
const el = (tag, cls, text) => {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  if (text !== undefined) node.textContent = text;
  return node;
};
const paint = (type) => TYPES[type] || TYPES.sem;
const haptic = (style = "light") => tg?.HapticFeedback?.impactOccurred?.(style);

/* ── данные ──────────────────────────────────────────────────────── */

/* Запрос к боту с таймаутом и повторами.

   Приложение живёт за быстрым туннелем, и тот иногда теряет соединение:
   запрос уходит и не доходит никуда. Без таймаута fetch в этом случае висит
   до последнего, и на экране вечно «Загружаем расписание…» — лечилось только
   тем, что человек сам перезапускал мини-апп по нескольку раз.

   Ответ 4xx повторять бессмысленно: это отказ по существу (не та подпись
   Telegram, нет такого файла), а не потеря пакета. Исключения — 408 и 429:
   сервер не дождался запроса или просит подождать, это как раз временное.

   POST повторяется, только если вызывающий явно сказал, что повтор безвреден
   (retry: true): запрос мог дойти и выполниться, а ответ — потеряться.
   Тяжёлые ручки получают свой таймаут (timeout): POST /api/source на
   незагруженном файле качает его с сайта прямо в запросе, и за 7 секунд это
   не успевает — раньше клиент трижды перезапускал скачивание и сообщал, что
   «сменился адрес». */
const API_TIMEOUT_MS = 7000;
const API_ATTEMPTS = 3;
// каталог сайта на пустой базе читается прямо в запросе настроек
const SETTINGS_TIMEOUT_MS = 30000;
// файл расписания скачивается и разбирается прямо в запросе выбора курса
const SOURCE_TIMEOUT_MS = 90000;
// справочник преподавателей сводится по всем файлам сразу
const TEACHERS_TIMEOUT_MS = 20000;

/* ── хранилище на устройстве ───────────────────────────────────────

   Все ключи привязаны к аккаунту Telegram. Адрес страницы у приложения
   общий для всех, кто открывает его на этом устройстве (два аккаунта в
   одном Telegram), и без привязки второй видел бы заметки и расписание
   первого, а то и отправлял бы боту его настройки. Без подписи Telegram
   (отладка в обычном браузере) — отдельный угол «guest».

   localStorage бывает недоступен (приватный режим, запрет на данные сайтов)
   и тогда бросает при любом обращении — поэтому все обращения молчаливые:
   без него приложение просто работает через сеть. */
const USER_SCOPE = String(tg?.initDataUnsafe?.user?.id || "guest");
const storeKey = (name) => `vstu.${USER_SCOPE}.${name}`;
// Ключи прежних версий, без привязки к аккаунту: чьи они — уже не узнать,
// поэтому не переносим, а удаляем. Всё это копии, истина у бота.
const LEGACY_KEYS = ["vstu.schedule", "vstu.real", "vstu.notes", "vstu.teacher",
  "vstu.teachers.cache", "vstu.teachers.dir", "vstu.teacher.cache", "vstu.prefs.dirty"];

function storeGet(name) {
  try {
    return localStorage.getItem(storeKey(name));
  } catch (err) {
    return null;
  }
}

/* Возвращает false, если записать не вышло (переполнен или запрещён). */
function storeSet(name, value) {
  try {
    localStorage.setItem(storeKey(name), value);
    return true;
  } catch (err) {
    return false;
  }
}

function storeDrop(name) {
  try {
    localStorage.removeItem(storeKey(name));
  } catch (err) {
    /* см. выше */
  }
}

function readJson(name) {
  try {
    return JSON.parse(storeGet(name) || "null");
  } catch (err) {
    return null;  // битая запись — как будто её нет
  }
}

const writeJson = (name, value) => storeSet(name, JSON.stringify(value));

function dropLegacyKeys() {
  try {
    LEGACY_KEYS.forEach((key) => localStorage.removeItem(key));
  } catch (err) {
    /* см. выше */
  }
}

/* Версия формата кэшей на устройстве. Кэш хранит ответы сервера как есть, и
   если структура JSON поменялась, старый ответ уронил бы отрисовку ещё до
   запроса к серверу — вечным спиннером. Чужая версия читается как пустой
   кэш. Поднимай вместе с SCHEDULE_FORMAT_VERSION в bot/webapp/api.py, когда
   клиент начинает ждать от ответов другого. */
const CACHE_FORMAT = 2;

/* ── кэш расписания на устройстве ──────────────────────────────────

   Файл на сайте перевыкладывают раз в несколько дней, а приложение
   открывают по несколько раз в день. Поэтому ответ /api/schedule лежит в
   localStorage: при запуске расписание рисуется из него сразу, до всякой
   сети, а у сервера спрашивается только «не изменилось ли». В запрос уходит
   заголовок If-None-Match с меткой version из прошлого ответа — если файл
   тот же, сервер отвечает 304 без тела и без чтения пар из базы.

   Вторая польза — обрыв связи. Адрес быстрого туннеля меняется при
   переподключении, и запросы из уже открытого окна уходят в никуда; теперь
   на экране в этот момент остаётся расписание из кэша, а не ошибка.

   Ящик кэша: {format, etag, checkedAt, data}. */
const CACHE_KEY = "schedule";
// Пока кэш моложе этого срока, сервер не спрашиваем вовсе: приложение часто
// сворачивают и открывают снова, и такие серии запросов ничего не приносят.
const CACHE_TRUST_MS = 5 * 60 * 1000;
const NOT_MODIFIED = Symbol("not-modified");

/* Сутки по часам устройства: «2026-10-04». */
const localIso = (ms = Date.now()) => {
  const at = new Date(ms);
  return iso(at.getFullYear(), at.getMonth() + 1, at.getDate());
};

/* Можно ли не спрашивать сервер. Кроме возраста — те же ли сутки: в ответе
   лежит «сегодня» (подсветка дня, ближайшие даты), и проверенный в 23:58
   кэш в 00:01 уже врёт, хотя ему три минуты. */
const trusted = (box) => Date.now() - box.checkedAt < CACHE_TRUST_MS
  && Date.now() >= box.checkedAt && localIso(box.checkedAt) === localIso();

/* Ящик годится, если он нашего формата и в нём то, без чего отрисовка
   упадёт. looksLike — проверка самих данных под конкретный ответ. */
const validBox = (box, looksLike) => !!box && box.format === CACHE_FORMAT
  && !!box.etag && typeof box.checkedAt === "number" && !!box.data && looksLike(box.data);

const scheduleShape = (data) => Array.isArray(data.weeks) && Array.isArray(data.months)
  && !!data.semester && !!data.group && !!data.index;

function readCache() {
  const box = readJson(CACHE_KEY);
  return validBox(box, scheduleShape) ? box : null;
}

function writeCache(box) {
  // переполнен или запрещён — обойдёмся без кэша
  writeJson(CACHE_KEY, Object.assign({ format: CACHE_FORMAT }, box));
}

const dropCache = () => storeDrop(CACHE_KEY);

/* Заметки к парам. Ключ — «id пары|дата», как их присылает сервер: заметка
   висит на конкретном занятии конкретного числа, а не на паре вообще.

   Копия в localStorage нужна для первого кадра: расписание поднимается из
   своего кэша мгновенно, и заметки должны появиться вместе с ним, а не через
   секунду после ответа сервера. Дальше список перезаписывается ответом
   /api/notes — он и есть истина. */
const NOTES_KEY = "notes";

function readNotes() {
  const box = readJson(NOTES_KEY);
  return box && typeof box === "object" && !Array.isArray(box) ? box : {};
}

const writeNotes = (notes) => writeJson(NOTES_KEY, notes);

/* Открытый преподаватель переживает перезапуск приложения: им пользуются и
   сами преподаватели, которым своя группа ни к чему. Хранит его бот, а здесь
   лежит копия — см. «личные настройки».

   Ответы /api/teacher лежат в кэше так же, как расписание группы: открытый
   однажды преподаватель встаёт на экран сразу, а у сервера спрашивается
   только «не изменилось ли» (If-None-Match -> 304). Хранятся несколько
   последних — студенты обычно смотрят двух-трёх своих преподавателей по
   очереди, и перекачивать каждого при переключении незачем. Самый давний
   вытесняется, чтобы кэш не рос без края: один ответ — десятки килобайт.

   Справочник для шторки выбора кэшируется отдельно, по группе: от неё
   зависит список «ведут у группы». */
const TEACHER_KEY = "teacher";
const TEACHERS_CACHE_KEY = "teachers.cache";
const TEACHERS_CACHE_SIZE = 6;
const DIRECTORY_KEY = "teachers.dir";

const readTeacher = () => storeGet(TEACHER_KEY) || "";
const writeTeacher = (name) => (name ? storeSet(TEACHER_KEY, name) : storeDrop(TEACHER_KEY));

const teacherShape = (data) => Array.isArray(data.weeks) && Array.isArray(data.months)
  && !!data.teacher && !!data.semester && !!data.index;
const directoryShape = (data) => Array.isArray(data.teachers) && Array.isArray(data.mine);

/* {имя: {format, etag, checkedAt, usedAt, data}} */
function readTeacherBoxes() {
  const all = readJson(TEACHERS_CACHE_KEY);
  return all && typeof all === "object" && !Array.isArray(all) ? all : {};
}

function readTeacherCache(name) {
  const box = readTeacherBoxes()[name];
  return validBox(box, teacherShape) ? box : null;
}

/* Запись заодно отмечает, что преподавателя открывали сейчас: по этой
   отметке и решается, кого вытеснить. */
function writeTeacherCache(name, box) {
  const all = readTeacherBoxes();
  all[name] = Object.assign({ format: CACHE_FORMAT }, box, { usedAt: Date.now() });
  Object.keys(all)
    .sort((a, b) => (all[b].usedAt || 0) - (all[a].usedAt || 0))
    .slice(TEACHERS_CACHE_SIZE)
    .forEach((old) => delete all[old]);
  // Места не хватило на всех — оставляем хотя бы открытого сейчас.
  if (!writeJson(TEACHERS_CACHE_KEY, all)) writeJson(TEACHERS_CACHE_KEY, { [name]: all[name] });
}

function dropTeacherCache(name) {
  const all = readTeacherBoxes();
  if (!(name in all)) return;
  delete all[name];
  writeJson(TEACHERS_CACHE_KEY, all);
}

/* Справочник для шторки выбора: {format, group, etag, checkedAt, data}. */
function readDirectory(group) {
  const box = readJson(DIRECTORY_KEY);
  return validBox(box, directoryShape) && box.group === group ? box : null;
}

const writeDirectory = (box) =>
  writeJson(DIRECTORY_KEY, Object.assign({ format: CACHE_FORMAT }, box));
const dropDirectory = () => storeDrop(DIRECTORY_KEY);

/* ── личные настройки: хранит бот, на устройстве копия ─────────────

   Это открытый преподаватель и группы, выбранные на каждом уровне образования.
   Раньше настройки жили только в localStorage. Но он привязан к адресу
   страницы, а адрес туннеля меняется при каждом перезапуске бота: на новом
   поддомене localStorage пустой, и настройки обнулялись. Теперь их хранит бот (/api/prefs), а копия на
   устройстве нужна для первого кадра — чтобы экран сразу был правильным.

   Правка уходит боту сразу и только своим ключом: бот дописывает настройки,
   а не заменяет (см. /api/prefs), поэтому одна настройка не затирает другую,
   о которой устройство ещё не знает.

   Не дошла — правка остаётся в списке неотправленных (он же лежит на
   устройстве), и при следующем запуске уходит снова, а не затирается
   прежним значением с сервера. Остальные ключи при запуске берутся у бота:
   их могли поменять с другого телефона. */
const PICK_KEYS = ["pick_bachelor", "pick_master"];
const PREFS_KEYS = ["teacher", ...PICK_KEYS];
const PREFS_PENDING_KEY = "prefs.pending";

/* Неотправленные правки {ключ: значение}. Держим в памяти, а на устройство
   кладём копию: без localStorage очередь всё равно должна работать. */
let prefsPending = (() => {
  const box = readJson(PREFS_PENDING_KEY);
  return box && typeof box === "object" && !Array.isArray(box) ? box : {};
})();

function savePending() {
  if (Object.keys(prefsPending).length) writeJson(PREFS_PENDING_KEY, prefsPending);
  else storeDrop(PREFS_PENDING_KEY);
}

/* Номер последней правки каждого ключа — по нему сверка понимает, что
   человек успел что-то переключить, пока шёл ответ бота. */
let prefsEdits = 0;
const prefsEditedAt = {};
let prefsQueue = Promise.resolve();

function pushPrefs(...keys) {
  keys.forEach((key) => {
    prefsPending[key] = state[key];
    prefsEditedAt[key] = ++prefsEdits;
  });
  savePending();
  sendPrefs();
}

/* Отправки идут строго по одной: быстрые переключения подряд не придут к
   боту в перевёрнутом порядке, а накопившиеся в очереди уйдут одним
   запросом — следующий заход очереди найдёт список уже пустым. */
function sendPrefs() {
  prefsQueue = prefsQueue.then(async () => {
    const batch = Object.assign({}, prefsPending);
    if (!Object.keys(batch).length) return;
    try {
      await api("/api/prefs", {
        method: "POST",
        body: JSON.stringify(batch),
        retry: true,  // значения абсолютные, а очередь последовательная
      });
    } catch (err) {
      // связи нет — правки остаются в списке, отправим при следующем запуске
      console.warn("настройки не отправлены:", err);
      return;
    }
    // снимаем только то, что не успели поменять снова за время запроса
    Object.keys(batch).forEach((key) => {
      if (prefsPending[key] === batch[key]) delete prefsPending[key];
    });
    savePending();
  });
}

/* Сверка при запуске. Идёт параллельно с загрузкой расписания: ответ
   крошечный и обычно приходит первым, так что экран сразу рисуется с
   правильными настройками. */
async function syncPrefs() {
  // недошедшее с прошлого запуска — отправляем, у бота оно старее
  sendPrefs();
  const since = prefsEdits;
  let data;
  try {
    data = await api("/api/prefs");
  } catch (err) {
    return;  // без связи остаёмся на копии с устройства
  }
  // Главнее ответа бота: неотправленные правки и всё, что человек успел
  // переключить, пока шёл ответ.
  const mine = new Set(PREFS_KEYS.filter((key) =>
    key in prefsPending || (prefsEditedAt[key] || 0) > since));
  const prefs = data && data.prefs && typeof data.prefs === "object" ? data.prefs : {};
  // Ключа у бота нет — первый запуск этой версии или настройку ещё ни разу
  // не трогали. Отдаём ему копию с устройства, а не затираем её пустой.
  const unknown = PREFS_KEYS.filter((key) =>
    !mine.has(key) && !(key in prefs) && state[key] !== null);
  adoptPrefs(prefs, mine);
  if (unknown.length) pushPrefs(...unknown);
}

/* Настройки от бота — на экран и в копию на устройстве. skip — ключи, где
   правка с устройства новее и ответ бота уже не в счёт. */
function adoptPrefs(prefs, skip) {
  let changed = false;
  let reload = false;
  if (!skip.has("teacher") && typeof prefs.teacher === "string"
      && prefs.teacher !== state.teacher) {
    state.teacher = prefs.teacher;
    state.tdata = null;
    state.terror = "";
    writeTeacher(state.teacher);
    reload = !!state.teacher;
    changed = true;
  }
  PICK_KEYS.forEach((key) => {
    if (skip.has(key) || !validPick(prefs[key])
        || JSON.stringify(prefs[key]) === JSON.stringify(state[key])) return;
    state[key] = prefs[key];
    writeJson(key, prefs[key]);
    changed = true;
  });
  if (!changed) return;
  render();
  if (!currentExams()) loadExams();
  if (reload) loadTeacher(state.teacher);
}

/* Что сейчас на экране: расписание преподавателя или группы. В настройках
   режим не действует — там всегда про свою группу, как в макете. */
const teacherMode = () => !!state.teacher && state.tab !== "settings";
const current = () => (teacherMode() ? state.tdata : state.data);
const currentLessons = () => (teacherMode() ? state.tlessons : state.lessons);
const hasSchedule = (data) => !!data && !data.empty;

/* Кого показать в строке пары на месте преподавателя. У преподавателя там
   группы: для него это главное «кто придёт». Больше трёх не влезает —
   остальные числом, полный список в шторке пары. */
function whoOf(lesson) {
  if (!lesson.groups) return lesson.teacher;
  const groups = lesson.groups;
  return groups.length > 3
    ? `${groups.slice(0, 2).join(", ")} +${groups.length - 2}`
    : groups.join(", ");
}

/* Пара преподавателя, которая есть и у своей группы, — с id этой пары.
   Заметки живут на расписании своей группы (сервер хранит их по группе),
   поэтому писать их можно только к таким парам. У остальных — null. */
function noteLessonOf(lesson) {
  if (!lesson.ids) return lesson;
  const own = lesson.ids.find((id) => state.lessons.has(id));
  return own ? Object.assign({}, lesson, { id: own }) : null;
}

const noteKey = (lessonId, iso) => `${lessonId}|${iso}`;
const noteAt = (lessonId, iso) => state.notes[noteKey(lessonId, iso)] || null;
const noteFor = (lessonId, iso) => noteAt(lessonId, iso)?.text || "";
const remindFor = (lessonId, iso) => noteAt(lessonId, iso)?.remind || "";

/* Заметки одной пары по её датам, в порядке занятий. Пара с одним лишь
   напоминанием тоже в списке: человек его поставил, значит должен видеть. */
function notesOfLesson(lesson) {
  return lesson.dates
    .map((iso) => Object.assign({ iso }, noteAt(lesson.id, iso)))
    .filter((item) => item.text || item.remind);
}

/* Номера запросов и правок заметок. Ответы /api/notes приходят в любом
   порядке: запоздавший ответ прежней группы не должен лечь поверх нового, а
   ответ, запрошенный до правки, — откатить её на экране. */
let notesTicket = 0;
let notesEdits = 0;
const notesEditedAt = new Map();

/* Возвращает true, если заметки на экране поменялись и их стоит перерисовать. */
async function loadNotes(groupId = "") {
  const ticket = ++notesTicket;
  const since = notesEdits;
  const query = groupId ? `?group_id=${groupId}` : "";
  const data = await api(`/api/notes${query}`);
  if (ticket !== notesTicket) return false;  // следом ушёл запрос новее
  const notes = {};
  (data.notes || []).forEach((item) => {
    notes[noteKey(item.lesson_id, item.date)] = {
      text: item.text || "",
      remind: item.remind || "",
    };
  });
  // Правки, сделанные после запроса, ответ ещё не видел — они главнее.
  notesEditedAt.forEach((edit, key) => {
    if (edit <= since) return;
    if (state.notes[key]) notes[key] = state.notes[key];
    else delete notes[key];
  });
  state.notes = notes;
  writeNotes(notes);
  return true;
}

/* Запись заметки или напоминания. Пустое значение сервер понимает как
   «удалить», а строка без текста и без напоминания у него просто исчезает.

   На экране правка показывается сразу, не дожидаясь ответа: человек уже
   закрыл клавиатуру, и ждать сеть ему незачем. Если запрос не дошёл — правим
   обратно и говорим об этом. */
async function saveNotePart(lessonId, iso, field, value, path) {
  const key = noteKey(lessonId, iso);
  const before = Object.assign({ text: "", remind: "" }, state.notes[key]);
  const clean = (value || "").trim();
  if (clean === before[field]) return;

  const after = Object.assign({}, before, { [field]: clean });
  // Удалили текст — уходит и напоминание: сервер делает то же самое.
  if (field === "text" && !clean) after.remind = "";
  if (after.text || after.remind) state.notes[key] = after;
  else delete state.notes[key];
  const edit = ++notesEdits;
  notesEditedAt.set(key, edit);
  writeNotes(state.notes);
  render();

  const body = { lesson_id: lessonId, date: iso };
  body[field === "text" ? "text" : "at"] = clean;
  try {
    // Без повторов: запоздавший повтор старой правки лёг бы поверх новой.
    await api(path, { method: "POST", body: JSON.stringify(body) });
  } catch (err) {
    // Откатываем, только если следом не было правки новее: иначе вернули бы
    // на экран то, что человек уже переписал.
    if (notesEditedAt.get(key) !== edit) {
      showToast((field === "text" ? "Заметка" : "Напоминание")
        + " не сохранилось: " + explainFailure(err));
      return;
    }
    if (before.text || before.remind) state.notes[key] = before;
    else delete state.notes[key];
    writeNotes(state.notes);
    render();
    showToast((field === "text" ? "Заметка" : "Напоминание")
      + " не сохранилось: " + explainFailure(err));
  }
}

const saveNote = (lessonId, iso, text) =>
  saveNotePart(lessonId, iso, "text", text, "/api/note");
const saveRemind = (lessonId, iso, at) =>
  saveNotePart(lessonId, iso, "remind", at, "/api/reminder");

/* Коротко о статусе — когда сервер не сказал ничего внятного сам. */
const STATUS_TEXT = {
  401: "Telegram не подтвердил вход",
  404: "не найдено",
  408: "сервер не дождался запроса",
  429: "слишком много запросов — подождите немного",
  502: "сервер недоступен",
  503: "сервер недоступен",
  504: "сервер не ответил вовремя",
};

/* Ошибка из ответа не-2xx. Сервер пишет причину текстом или JSON
   ({error | message, reason}); туннель на 5xx присылает целую HTML-страницу —
   её на экран не выводим, только короткое сообщение по статусу. */
async function failureOf(resp) {
  let raw = "";
  try {
    raw = (await resp.text()).trim();
  } catch (err) {
    /* тело не дочиталось — хватит статуса */
  }
  let message = "";
  let reason = "";
  if (raw.startsWith("{")) {
    try {
      const body = JSON.parse(raw);
      reason = typeof body.reason === "string" ? body.reason : "";
      message = [body.error, body.message, body.text].find((v) => typeof v === "string") || "";
    } catch (err) {
      /* не JSON — ниже возьмём статус */
    }
  } else if (!raw.startsWith("<")) {
    message = raw;
  }
  if (!message || message.length > 200) {
    message = STATUS_TEXT[resp.status]
      || (resp.status >= 500 ? `ошибка сервера (${resp.status})` : `ошибка ${resp.status}`);
  }
  const err = new Error(message);
  err.status = resp.status;
  err.reason = reason;
  // Временное — только 408, 429 и 5xx; остальные 4xx — отказ по существу.
  err.final = resp.status >= 400 && resp.status < 500
    && resp.status !== 408 && resp.status !== 429;
  if (resp.status === 429) {
    const wait = Number(resp.headers.get("Retry-After"));
    err.waitMs = Number.isFinite(wait) && wait > 0 ? Math.min(wait, 10) * 1000 : 2000;
  }
  return err;
}

/* options сверх обычных fetch: timeout — свой таймаут в мс, retry — можно
   ли повторять POST (GET повторяется всегда). */
async function api(path, options = {}) {
  const { timeout = API_TIMEOUT_MS, retry, ...init } = options;
  const method = (init.method || "GET").toUpperCase();
  const attempts = method === "GET" || retry ? API_ATTEMPTS : 1;
  let lastError;
  for (let attempt = 1; attempt <= attempts; attempt++) {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), timeout);
    try {
      const headers = Object.assign(
        { "Content-Type": "application/json" }, init.headers || {});
      if (tg?.initData) headers["X-Telegram-Init-Data"] = tg.initData;
      const resp = await fetch(path,
        Object.assign({}, init, { headers, signal: controller.signal }));
      // 304 — расписание не менялось, тела в ответе нет. Проверка идёт до
      // resp.ok: там только 200-299, и иначе этот ответ ушёл бы в ошибку.
      if (resp.status === 304) return NOT_MODIFIED;
      if (!resp.ok) throw await failureOf(resp);
      try {
        return await resp.json();
      } catch (bad) {
        // 200 с HTML вместо JSON — заглушка туннеля; текст разбора не нужен
        if (bad.name === "AbortError") throw bad;
        throw new Error("сервер прислал непонятный ответ");
      }
    } catch (err) {
      if (err.name === "AbortError") {
        lastError = new Error("сервер не ответил вовремя");
        lastError.timeout = true;
      } else {
        lastError = err;
      }
      if (err.final || attempt === attempts) break;
      // Экран ждёт молча почти двадцать секунд — говорим, что происходит,
      // иначе повторы неотличимы от зависания.
      document.dispatchEvent(new CustomEvent("api-retry", { detail: attempt + 1 }));
      await new Promise((done) => setTimeout(done, err.waitMs || 500 * attempt));
    } finally {
      clearTimeout(timer);
    }
  }
  throw lastError;
}

function applyData(data) {
  // Группу сменили с другого устройства — экзамены прежней уже не про неё.
  const before = hasSchedule(state.data) ? state.data.group.id : 0;
  const moved = before && hasSchedule(data) && data.group.id !== before;
  state.data = data;
  state.lessons = new Map();
  if (!data.empty) {
    data.weeks.forEach((week) => week.days.forEach((day) =>
      day.lessons.forEach((lesson) => state.lessons.set(lesson.id, lesson))));
  }
  if (moved) {
    dropGroupExams();
    loadExams();
  }
  render();
}

/* Номер запроса расписания. Запоздавший ответ прежней группы (человек уже
   выбрал другую) не должен ни лечь на экран, ни попасть в кэш. */
let scheduleTicket = 0;
const cancelSchedule = () => { scheduleTicket++; };

/* Группу запроса называет сервер (выбор хранит он, ставится через
   POST /api/group); group_id в адресе выбор не меняет. */
async function loadSchedule(groupId, etag = "") {
  const ticket = ++scheduleTicket;
  const query = groupId ? `?group_id=${groupId}` : "";
  const data = await api(`/api/schedule${query}`,
    etag ? { headers: { "If-None-Match": etag } } : {});
  if (ticket !== scheduleTicket) return;

  if (data === NOT_MODIFIED) {
    // На экране уже то же самое — только продлеваем срок доверия кэшу.
    const box = readCache();
    if (box) {
      box.checkedAt = Date.now();
      writeCache(box);
    }
    return;
  }

  applyData(data);
  if (data.empty || !data.version) {
    // Группа ещё не выбрана — хранить нечего, а прошлый кэш уже не про неё.
    dropCache();
    return;
  }
  writeCache({ etag: data.version, checkedAt: Date.now(), data });
}

/* ── экзамены ──────────────────────────────────────────────────────

   В сессию вкладки «Расписание» и «Календарь» показывают экзамены, а не пары.
   Переключаются они сами: границы сессии присылает сервер — с 1 января по
   день последнего экзамена в университете. Кнопки «Пары | Экзамены» в шапке
   дают посмотреть другое в любой момент, а после последнего экзамена исчезают
   вместе с экзаменами. Ручной выбор живёт до закрытия
   приложения и нигде не хранится. Запомненный «на время сессии» выбор
   остался бы и после неё, и пары сами бы не вернулись.

   Ответ /api/exams кэшируется так же, как расписание, отдельно для своей
   группы и для каждого преподавателя. */
const EXAMS_KEY = "exams";
const EXAMS_CACHE_SIZE = 4;
// Сколько первый запуск ждёт экзамены, прежде чем рисовать пары: без этого в
// сессию на экране мелькало бы расписание пар.
const EXAMS_FIRST_WAIT_MS = 2500;
const GROUP_OWNER = "group";

const examsOwner = () => (state.teacher ? `teacher:${state.teacher}` : GROUP_OWNER);
const examsShape = (data) => Array.isArray(data.exams)
  && (data.session === null || typeof data.session?.to === "string");

/* Есть ли что переключать: экзамены выложены, и последний ещё не прошёл. День
   сверяем и здесь, а не только на сервере: в кэше может лежать сессия, которая
   вчера кончилась. */
const sessionOpen = () => !!state.session && mskNow().day <= state.session.to;
const inSession = () => sessionOpen() && mskNow().day >= state.session.from;

/* Что сейчас показывать на «Расписании» и «Календаре». */
const examMode = () => state.tab !== "settings" && sessionOpen()
  && (state.mode ? state.mode === "exams" : inSession());

/* Экзамены того, кто сейчас на экране; null — ещё не пришли. */
const currentExams = () =>
  (state.exams && state.exams.owner === examsOwner() ? state.exams.data : null);

function readExamBoxes() {
  const all = readJson(EXAMS_KEY);
  return all && typeof all === "object" && !Array.isArray(all) ? all : {};
}

function writeExamBox(owner, box) {
  const all = readExamBoxes();
  all[owner] = Object.assign({ format: CACHE_FORMAT }, box);
  // своя группа остаётся всегда, вытесняются давно открытые преподаватели
  Object.keys(all).filter((key) => key !== GROUP_OWNER)
    .sort((a, b) => (all[b].checkedAt || 0) - (all[a].checkedAt || 0))
    .slice(EXAMS_CACHE_SIZE)
    .forEach((old) => delete all[old]);
  writeJson(EXAMS_KEY, all);
}

function dropGroupExams() {
  const all = readExamBoxes();
  delete all[GROUP_OWNER];
  writeJson(EXAMS_KEY, all);
  if (state.exams?.owner === GROUP_OWNER) state.exams = null;
}

function applyExams(owner, data) {
  state.session = data.session;
  state.exams = { owner, data };
  state.eerror = "";
}

/* Из кэша сразу, у сервера — условным запросом. Ошибку показывает только
   экран экзаменов: расписанию пар она не мешает. */
let examsTicket = 0;
async function loadExams() {
  const ticket = ++examsTicket;
  const owner = examsOwner();
  const saved = readExamBoxes()[owner];
  const cached = validBox(saved, examsShape) ? saved : null;
  state.eerror = "";
  if (cached) {
    applyExams(owner, cached.data);
    render();
    if (trusted(cached)) return;
  }
  const query = state.teacher ? `?name=${encodeURIComponent(state.teacher)}` : "";
  try {
    const data = await api(`/api/exams${query}`,
      cached ? { headers: { "If-None-Match": cached.etag } } : {});
    if (ticket !== examsTicket) return;  // следом ушёл запрос новее
    if (data === NOT_MODIFIED) {
      writeExamBox(owner, Object.assign(cached, { checkedAt: Date.now() }));
      return;
    }
    writeExamBox(owner, { etag: data.version, checkedAt: Date.now(), data });
    applyExams(owner, data);
    render();
  } catch (err) {
    console.warn("экзамены не загрузились:", err);
    if (ticket !== examsTicket || currentExams()) return;
    state.eerror = explainFailure(err);
    render();
  }
}

function pickMode(mode) {
  haptic();
  state.mode = mode;
  render();
  toTop();
}

/* ── режим преподавателя ─────────────────────────────────────────── */

function applyTeacher(data) {
  state.tdata = data;
  state.terror = "";
  state.tlessons = new Map();
  data.weeks.forEach((week) => week.days.forEach((day) =>
    day.lessons.forEach((lesson) => state.tlessons.set(lesson.id, lesson))));
}

/* Расписание преподавателя — по той же схеме, что и группы: из кэша сразу,
   у сервера условным запросом. Пока ответ шёл, человек мог выбрать другого
   преподавателя или вернуться к группе — тогда ответ уже не нужен. */
async function loadTeacher(name) {
  let cached = readTeacherCache(name);
  if (cached) {
    try {
      applyTeacher(cached.data);
      render();
    } catch (err) {
      // Кэш прошёл проверку формы, но отрисовку всё равно уронил — выбрасываем
      // его и идём к серверу, как будто кэша не было.
      console.error("кэш преподавателя не подошёл:", err);
      dropTeacherCache(name);
      cached = null;
      state.tdata = null;
      render();
    }
    if (cached && trusted(cached)) {
      writeTeacherCache(name, cached);  // только отметка «открывали сейчас»
      return;
    }
  }
  try {
    const data = await api(`/api/teacher?name=${encodeURIComponent(name)}`,
      cached ? { headers: { "If-None-Match": cached.etag } } : {});
    // В кэш кладём в любом случае: даже если человек уже переключился,
    // ответ пригодится, когда он вернётся к этому преподавателю.
    if (data === NOT_MODIFIED) {
      writeTeacherCache(name, Object.assign(cached, { checkedAt: Date.now() }));
      return;
    }
    writeTeacherCache(name, { etag: data.version, checkedAt: Date.now(), data });
    if (state.teacher !== name) return;
    applyTeacher(data);
    render();
  } catch (err) {
    if (err.status === 404) {
      // Преподавателя больше нет ни в одном файле (перезалив, другое
      // написание фамилии). Кэш его — уже неправда, даже если он на экране:
      // убираем и возвращаемся к своей группе, сказав почему.
      dropTeacherCache(name);
      if (state.teacher !== name) return;
      resetTeacher();
      render();
      showToast(`${name} — в расписаниях не найден, показываем группу`);
      return;
    }
    if (state.teacher !== name || state.tdata) return;
    state.terror = explainFailure(err);
    render();
  }
}

/* Возврат к своей группе — общая часть кнопки в шапке, «Назад» и случаев,
   когда режим сбрасывает само приложение. */
function resetTeacher() {
  state.teacher = "";
  state.tdata = null;
  state.terror = "";
  writeTeacher("");
  pushPrefs("teacher");
  loadExams();
}

function pickTeacher(name) {
  haptic("medium");
  state.teacher = name;
  state.tdata = null;
  state.terror = "";
  writeTeacher(name);
  pushPrefs("teacher");
  if (state.tab === "settings") state.tab = "list";
  render();
  toTop();
  loadTeacher(name);
  loadExams();
}

function clearTeacher() {
  haptic();
  resetTeacher();
  render();
  toTop();
}

/* Справочник для шторки выбора: все преподаватели и те, кто ведёт у
   группы. Меняется только с перезаливом файлов, поэтому живёт в кэше, как
   расписание: шторка открывается сразу из него, а сервер отвечает 304.
   Возвращает true, если пришёл новый справочник и шторку стоит перерисовать. */
const directoryGroup = () => (hasSchedule(state.data) ? String(state.data.group.id) : "");

function cachedDirectory() {
  if (!state.teachers) state.teachers = readDirectory(directoryGroup())?.data || null;
  return state.teachers;
}

async function loadTeachers() {
  const group = directoryGroup();
  const cached = readDirectory(group);
  if (cached && trusted(cached)) {
    state.teachers = cached.data;
    return false;
  }
  const data = await api(`/api/teachers${group ? `?group_id=${group}` : ""}`,
    Object.assign({ timeout: TEACHERS_TIMEOUT_MS },
      cached ? { headers: { "If-None-Match": cached.etag } } : {}));
  if (group !== directoryGroup()) return false;  // группу успели сменить
  if (data === NOT_MODIFIED) {
    writeDirectory(Object.assign(cached, { checkedAt: Date.now() }));
    state.teachers = cached.data;
    return false;
  }
  writeDirectory({ group, etag: data.version, checkedAt: Date.now(), data });
  state.teachers = data;
  return true;
}

/* ── шапка ───────────────────────────────────────────────────────── */

const ICON_PERSON = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" '
  + 'stroke-width="2" stroke-linecap="round" stroke-linejoin="round">'
  + '<circle cx="12" cy="8" r="4"></circle><path d="M4 21c0-4 3.6-7 8-7s8 3 8 7"></path></svg>';
const ICON_CHEVRON = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" '
  + 'stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round">'
  + '<path d="M6 9l6 6 6-6"></path></svg>';
const ICON_SEARCH = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" '
  + 'stroke-width="2" stroke-linecap="round" stroke-linejoin="round">'
  + '<circle cx="11" cy="11" r="7"></circle><path d="M20 20l-4-4"></path></svg>';

/* Заголовок шапки ужимается, пока не влезет, но не мельче 16px — дальше
   уже многоточие. Рядом с ним кнопка режима и «Сейчас», и на телефоне
   шириной 375px фамилия преподавателя в 20px обрезалась на полуслове. */
const TITLE_MIN_PX = 16;

function fitTitle() {
  const title = document.querySelector("#topbar .screen-title");
  if (!title) return;
  title.style.fontSize = "";
  let size = parseFloat(getComputedStyle(title).fontSize);
  while (title.scrollWidth > title.clientWidth && size > TITLE_MIN_PX) {
    size -= 1;
    title.style.fontSize = `${size}px`;
  }
}

/* «18 пар · 20 групп» под именем преподавателя. */
const groupsWord = (n) => `${n} ${plural(n, "группа", "группы", "групп")}`;
const examsWord = (n) => `${n} ${plural(n, "экзамен", "экзамена", "экзаменов")}`;

/* «сегодня», «завтра», «через 5 дней» — сколько до экзамена. */
function daysAhead(day) {
  const left = daysBetween(mskNow().day, day);
  if (left < 0) return "прошёл";
  if (left === 0) return "сегодня";
  if (left === 1) return "завтра";
  return `через ${left} ${plural(left, "день", "дня", "дней")}`;
}

/* То же для шапки: рядом имя преподавателя, и «через 10 дней» съедало его. */
const soonLabel = (day) =>
  (daysBetween(mskNow().day, day) <= 1 ? daysAhead(day) : shortDate(day));

/* Экзамены, которые ещё впереди, включая сегодняшний. */
const examsAhead = (exams) => exams.filter((exam) => exam.date && exam.date >= mskNow().day);

function examsSummary(exams) {
  const groups = new Set(exams.flatMap((exam) => exam.groups || []));
  return groups.size ? `${examsWord(exams.length)} · ${groupsWord(groups.size)}`
    : examsWord(exams.length);
}

/* «Пары | Экзамены» — есть, только пока сессия не кончилась (см. sessionOpen). */
function modeSwitch() {
  const seg = el("div", "seg mode-seg");
  const on = examMode();
  [["lessons", "Пары", !on], ["exams", "Экзамены", on]].forEach(([mode, label, active]) => {
    const btn = el("button", active ? "on" : null, label);
    btn.type = "button";
    btn.setAttribute("aria-pressed", String(active));
    btn.onclick = () => pickMode(mode);
    seg.append(btn);
  });
  return seg;
}

function renderTopbar() {
  const bar = $("topbar");
  bar.replaceChildren();
  const data = current();
  const loaded = hasSchedule(data);
  const tmode = teacherMode();
  const emode = examMode();
  const exams = currentExams()?.exams || [];

  const row = el("div", "topbar-row");
  // В режиме преподавателя заголовок — кнопка: имя со стрелкой вниз
  // открывает выбор другого преподавателя, как в макете.
  const titles = el("button", `title-col${tmode ? " pickable" : ""}`);
  titles.type = "button";

  // Группа выбирается в настройках, поэтому в шапке это просто заголовок.
  // Дефис в названии заменён тонким пробелом — так в макете: «САПР 1.4».
  let title = "Расписание";
  let sub = "Группа не выбрана";
  if (state.tab === "settings") {
    title = "Настройки";
    sub = "";
  } else if (tmode) {
    // «Преподаватель» уже написано на зелёной кнопке справа — под именем
    // только счёт, иначе на узком телефоне подпись уходит в многоточие
    title = state.teacher;
    if (emode) sub = currentExams() ? examsSummary(exams) : "загружаем экзамены…";
    else sub = loaded
      ? `${pluralPairs(data.teacher.lessons).toLowerCase()} · ${groupsWord(data.teacher.groups)}`
      : "загружаем расписание…";
  } else if (loaded) {
    title = data.group.name.replace("-", " ");
    // Подписи под группой нет, как в макете 2a: уровень, курс и факультет
    // видны в настройках, а рядом с кнопкой режима строка всё равно
    // обрезалась многоточием.
    sub = "";
  }
  const line = el("span", "title-line");
  line.append(el("span", `screen-title${tmode ? " small" : ""}`, title));
  if (tmode) {
    const chev = el("span", "title-chev");
    chev.innerHTML = ICON_CHEVRON;
    line.append(chev);
    titles.onclick = () => { haptic(); openTeacherPicker(); };
  }
  titles.append(line);
  if (sub) titles.append(el("span", "subtitle", sub));
  row.append(titles);

  const right = el("div", "top-right");
  if (state.tab !== "settings") {
    // Кнопка режима: показывает, чьё расписание на экране. Из группы
    // открывает выбор преподавателя, из преподавателя возвращает к группе.
    const pill = el("button", `mode-pill${tmode ? " on" : ""}`);
    pill.type = "button";
    pill.innerHTML = ICON_PERSON;
    pill.append(el("span", null, tmode ? "Преподаватель" : "Группа"));
    pill.onclick = () => {
      if (tmode) clearTeacher();
      else { haptic(); openTeacherPicker(); }
    };
    right.append(pill);
  }
  const next = emode ? examsAhead(exams)[0] : null;
  if (next) {
    const soon = el("div", "now-col");
    soon.append(el("div", "now-label", "ЭКЗАМЕН"), el("div", "now-week", soonLabel(next.date)));
    right.append(soon);
  } else if (loaded && !emode) {
    const now = el("div", "now-col");
    now.append(el("div", "now-label", "СЕЙЧАС"),
      el("div", "now-week", `Неделя ${data.semester.current_week}`));
    right.append(now);
  }
  if (right.childElementCount) row.append(right);
  bar.append(row);
  fitTitle();

  if (state.tab === "settings") {
    syncTopbarHeight();
    return;
  }

  if (sessionOpen()) bar.append(modeSwitch());
  if (emode) {
    if (exams.length) {
      const left = el("div", "busy-row");
      left.append(el("span", "label", "Осталось экзаменов:"),
        el("span", "value", `${examsAhead(exams).length} / ${exams.length}`),
        el("span", "year", state.session.key.slice(0, 4)));
      bar.append(left);
    }
    syncTopbarHeight();
    return;
  }

  if (state.tab === "list" && loaded) {
    const seg = el("div", "seg");
    [["both", "Обе недели"], ["1", "1-я"], ["2", "2-я"]].forEach(([key, label]) => {
      const btn = el("button", state.filter === key ? "on" : null, label);
      btn.onclick = () => { haptic(); state.filter = key; render(); toTop(); };
      seg.append(btn);
    });
    bar.append(seg);
  } else if (loaded) {
    const busy = el("div", "busy-row");
    busy.append(el("span", "label", "Занято дней:"),
      el("span", "value", `${data.busy.days} / ${data.busy.study_days}`),
      // год прямо из строки «ГГГГ-ММ-ДД»: new Date() разобрал бы её как
      // полночь UTC, и западнее Гринвича 1 января стало бы прошлым годом
      el("span", "year", String(data.semester.start).slice(0, 4)));
    bar.append(busy);
  }

  if (!loaded) {
    syncTopbarHeight();
    return;
  }

  const legend = el("div", "legend");
  TYPE_ORDER.forEach((type) => {
    const item = el("div", "legend-item");
    const dot = el("span", "legend-dot");
    dot.style.background = paint(type).color;
    item.append(dot, el("span", "legend-label", paint(type).label));
    legend.append(item);
  });
  bar.append(legend);
}

/* ── вкладка «Расписание» ────────────────────────────────────────── */

/* Пары дня, которые идут на этом повторении недели.

   В шаблоне учебного отдела две пары могут делить один слот: у САПР-1.4 во
   вторник недели 1 стоят и лаба (29.09, 27.10, …), и лекция (15.09, 13.10,
   …) — обе в неделе 1, но в конкретный вторник идёт ровно одна. Приложение
   рисовало такой слот блоком «2 ПАРЫ», и какая будет на самом деле — было не
   видно.

   Поэтому остаются те, у которых есть дата внутри границ недели (week.from …
   week.to — ближайшее её повторение, оно же подписано в шапке); остальные
   видны в «Календаре». Даты приходят строками «ГГГГ-ММ-ДД», поэтому
   сравниваются как есть.

   Пары без дат остаются всегда: расчёт мог не найти ни одной (файл без
   колонок с числами месяцев), и спрятать такую пару хуже, чем показать. */
function realLessons(week, day) {
  if (!week.from || !week.to) return day.lessons;
  return day.lessons.filter((lesson) => !lesson.dates.length
    || lesson.dates.some((on) => on >= week.from && on <= week.to));
}

/* Подпись дня: одна дата вместо перечня всех дат
   этого дня за месяц («01 · 15 · 29 сент»). Берём её у самих пар — так она
   точно про то, что показано ниже. */
function realDayLabel(week, day) {
  for (const lesson of day.lessons) {
    const hit = lesson.dates.find((on) => on >= week.from && on <= week.to);
    if (hit) return shortDate(hit);
  }
  return day.dates;
}

function groupByTime(lessons) {
  const order = [], map = new Map();
  lessons.forEach((lesson) => {
    const key = `${lesson.start}|${lesson.end}|${lesson.slot}`;
    if (!map.has(key)) { map.set(key, []); order.push(key); }
    map.get(key).push(lesson);
  });
  return order.map((key) => map.get(key));
}

/* Плашка заметки — из макета: тонкая полоса слева, дата мелким моноширинным
   и сам текст. В шторке дня дата не нужна: она там и так в заголовке. */
function noteLine(dateLabel, text, remind) {
  const row = el("div", "note");
  row.append(el("span", "note-bar"));
  const body = el("div", "note-body");
  if (dateLabel) body.append(el("div", "note-date", dateLabel));
  if (text) body.append(el("div", "note-text", text));
  if (remind) {
    const bell = el("div", "note-rem");
    bell.append(el("span", "dot"), el("span", "when", remindLabel(remind)));
    body.append(bell);
  }
  row.append(body);
  return row;
}

/* «2026-09-27T09:00» -> «27.09, 09:00» — как подписано в макете. */
function remindLabel(at) {
  if (!at) return "выкл";
  const [day, time] = at.split("T");
  return `${shortDate(day)}, ${time.slice(0, 5)}`;
}

/* Короткое сообщение внизу экрана: сейчас — единственное место, где человеку
   нужно сказать, что правка не уехала на сервер. */
function showToast(text) {
  document.querySelector(".toast")?.remove();
  const box = el("div", "toast", text);
  document.body.append(box);
  setTimeout(() => box.remove(), 3500);
}

/* Выполнить fn, когда закончится тап, который сейчас идёт.

   Нужен там, где перерисовка случается посреди тапа: blur поля приходит на
   mousedown, и если в этот момент пересоздать узлы, click достаётся уже
   никому. Ждём сам click (он всплывает до document после обработчика
   кнопки) или, если клика не будет — клавиатуру убрали кнопкой «Готово»,
   палец увели в сторону, — короткий таймер после отпускания. */
let pointerHeld = false;
document.addEventListener("pointerdown", () => { pointerHeld = true; }, true);
document.addEventListener("pointerup", () => { pointerHeld = false; }, true);
document.addEventListener("pointercancel", () => { pointerHeld = false; }, true);

function afterTap(fn) {
  let done = false;
  const run = () => {
    if (done) return;
    done = true;
    document.removeEventListener("click", run);
    document.removeEventListener("pointerup", arm);
    document.removeEventListener("pointercancel", arm);
    fn();
  };
  const arm = () => setTimeout(run, 300);
  document.addEventListener("click", run);
  if (pointerHeld) {
    document.addEventListener("pointerup", arm);
    document.addEventListener("pointercancel", arm);
  } else {
    arm();
  }
}

function lessonNode(lesson) {
  const node = el("button", "lesson");
  const bar = el("div", "lesson-bar");
  bar.style.background = paint(lesson.type).color;

  const main = el("div", "lesson-main");
  main.append(el("div", "lesson-title", lesson.title));

  const meta = el("div", "lesson-meta");
  const badge = el("span", "type-badge", paint(lesson.type).label);
  badge.style.background = paint(lesson.type).color;
  meta.append(badge);
  if (lesson.room) meta.append(el("span", "lesson-room", lesson.room));
  if (whoOf(lesson)) meta.append(el("span", "lesson-teacher", whoOf(lesson)));
  main.append(meta);

  if (lesson.dates.length) {
    // в карточке показываем не больше шести дат, полный список — в шторке
    const shown = lesson.dates.slice(0, 6).map(shortDate).join(", ");
    const tail = lesson.dates.length > 6 ? ` +${lesson.dates.length - 6}` : "";
    main.append(el("div", "lesson-dates", shown + tail));
  } else if (lesson.note) {
    main.append(el("div", "lesson-dates", lesson.note));
  }

  const own = noteLessonOf(lesson);
  const notes = own ? notesOfLesson(own) : [];
  if (notes.length) {
    const box = el("div", "notes");
    notes.forEach((item) =>
      box.append(noteLine(shortDate(item.iso), item.text, item.remind)));
    main.append(box);
  }

  node.append(bar, main);
  node.onclick = () => { haptic(); openLessonSheet(lesson); };
  return node;
}

function renderList() {
  const view = $("view");
  const wrap = el("div", "list");
  const weeks = current().weeks.filter((w) => state.filter === "both" || String(w.id) === state.filter);
  const { start, title } = current().semester;
  // Новый семестр уже загружен, но ещё не начался — говорим, с какого дня пары
  if (mskNow().day < start) {
    wrap.append(el("div", "exam-note between", `${title}: занятия с ${dayMonth(start)}.`));
  }

  weeks.forEach((week) => {
    // пустые дни в финальном макете скрыты; день может опустеть и здесь —
    // значит на этой неделе он свободен
    const days = week.days
      .map((day) => Object.assign({}, day, { lessons: realLessons(week, day) }))
      .filter((day) => day.lessons.length);
    const total = days.reduce((sum, day) => sum + day.lessons.length, 0);

    const block = el("div", "week");
    const head = el("div", `week-head${week.id === 2 ? " w2" : ""}`);
    head.append(el("span", "label", week.label), el("span", "range", week.range),
      // счётчик с сервера считает весь шаблон недели, после фильтра он другой
      el("span", "count", pluralPairs(total).toLowerCase()));
    block.append(head);

    if (!days.length) {
      const empty = el("div", "day empty");
      const line = el("div", "no-lessons");
      line.append(el("span", "t1", "Пар нет"), el("span", "t2", "вся неделя свободна"));
      empty.append(line);
      block.append(empty);
    }

    days.forEach((day) => {
      const card = el("div", `day${day.is_today ? " today" : ""}`);
      const head2 = el("div", "day-head");
      head2.append(el("span", "short", day.short), el("span", "name", day.name));
      if (day.is_today) head2.append(el("span", "badge", "СЕГОДНЯ"));
      head2.append(el("span", "dates", realDayLabel(week, day)));
      card.append(head2);

      const slots = el("div", "slots");
      groupByTime(day.lessons).forEach((items) => {
        const first = items[0];
        const sameType = items.every((x) => x.type === first.type);
        const slot = el("div", `slot${sameType ? "" : " mixed"}`);
        if (sameType) slot.style.background = paint(first.type).tint;

        const time = el("div", "slot-time");
        time.append(el("div", "start", first.start), el("div", "end", first.end),
          el("div", "num", first.slot));
        if (items.length > 1) time.append(el("div", "split", pluralPairs(items.length)));

        const list = el("div", "slot-items");
        items.forEach((lesson) => list.append(lessonNode(lesson)));

        slot.append(time, list);
        slots.append(slot);
      });
      card.append(slots);
      block.append(card);
    });
    wrap.append(block);
  });

  const foot = el("div", "foot");
  const link = el("a", null, "источник: расписание ВолгГТУ");
  link.href = SOURCE_URL;
  link.target = "_blank";
  link.rel = "noopener";
  foot.append(link);
  wrap.append(foot);

  view.replaceChildren(wrap);
}

/* ── экзамены: список ────────────────────────────────────────────── */

const dayMonth = (day) => {
  const [, m, d] = day.split("-").map(Number);
  return `${d} ${MONTHS_GEN[m - 1]}`;
};
const dowOf = (day) => (new Date(`${day}T00:00:00Z`).getUTCDay() + 6) % 7;

/* Строка экзамена: в списке — кнопка, в шторке дня — просто блок. */
function examNode(exam, tag) {
  const node = el(tag, "lesson");
  const bar = el("div", "lesson-bar");
  bar.style.background = paint("exam").color;
  const main = el("div", "lesson-main");
  main.append(el("div", "lesson-title", exam.title));
  const meta = el("div", "lesson-meta");
  const badge = el("span", "type-badge", paint("exam").label);
  badge.style.background = paint("exam").color;
  meta.append(badge);
  if (exam.room) meta.append(el("span", "lesson-room", exam.room));
  if (whoOf(exam)) meta.append(el("span", "lesson-teacher", whoOf(exam)));
  main.append(meta);
  node.append(bar, main);
  return node;
}

function examSlot(exam, tag) {
  const slot = el("div", "slot");
  slot.style.background = paint("exam").tint;
  const time = el("div", "slot-time");
  time.append(el("div", "start", exam.start || "—"));
  const list = el("div", "slot-items");
  const node = examNode(exam, tag);
  if (tag === "button") node.onclick = () => { haptic(); openExamSheet(exam); };
  list.append(node);
  slot.append(time, list);
  return slot;
}

/* Одним списком по дням: чётных и нечётных недель в сессии нет, а экзамен
   бывает и в воскресенье, которого в сетке пар не существует. */
function renderExamList() {
  const { exams, exam_group: examGroup } = currentExams();
  const wrap = el("div", "list");
  const block = el("div", "week");

  const dated = exams.filter((exam) => exam.date);
  const head = el("div", "week-head exams");
  head.append(el("span", "label", state.session.title.toUpperCase()));
  if (dated.length) {
    head.append(el("span", "range",
      `${shortDate(dated[0].date)} – ${shortDate(dated[dated.length - 1].date)}`));
  }
  head.append(el("span", "count", examsWord(exams.length)));
  block.append(head);

  if (examGroup) {
    block.append(el("div", "exam-note", `В файле экзаменов группа записана как ${examGroup}.`));
  }

  const byDay = new Map();
  exams.forEach((exam) => {
    if (!byDay.has(exam.date)) byDay.set(exam.date, []);
    byDay.get(exam.date).push(exam);
  });
  const today = mskNow().day;
  byDay.forEach((items, day) => {
    const past = day && day < today;
    const card = el("div", `day${day === today ? " today" : ""}${past ? " past" : ""}`);
    const top = el("div", "day-head");
    if (day) {
      top.append(el("span", "short", DOW[dowOf(day)]), el("span", "name", dayMonth(day)));
      if (day === today) top.append(el("span", "badge", "СЕГОДНЯ"));
      else top.append(el("span", "dates", daysAhead(day)));
    } else {
      // дату в файле разобрать не удалось — показываем запись как есть
      const raw = items.map((exam) => exam.date_text).find(Boolean);
      top.append(el("span", "name", "Дата не распознана"));
      if (raw) top.append(el("span", "dates", `в файле: ${raw}`));
    }
    const slots = el("div", "slots");
    items.forEach((exam) => slots.append(examSlot(exam, "button")));
    card.append(top, slots);
    block.append(card);
  });
  wrap.append(block);

  const foot = el("div", "foot");
  const link = el("a", null, "источник: расписание экзаменов ВолгГТУ");
  link.href = EXAMS_URL;
  link.target = "_blank";
  link.rel = "noopener";
  foot.append(link);
  wrap.append(foot);
  $("view").replaceChildren(wrap);
}

/* Экран экзаменов целиком -> false, если показать нечего и не о чем сказать:
   группа ещё не выбрана или её расписание не загрузилось, и об этом скажет
   обычный экран. */
function renderExams() {
  const box = currentExams();
  if (!teacherMode() && !hasSchedule(state.data) && !box?.exams.length) return false;
  if (!box) {
    if (state.eerror) showError(state.eerror, () => { loadExams(); render(); });
    else $("view").replaceChildren(loadingBox("Загружаем экзамены…"));
    return true;
  }
  if (!box.exams.length) {
    const empty = el("div", "state");
    const who = teacherMode() ? "этого преподавателя" : `группы ${state.data.group.name}`;
    empty.append(el("b", null, "Экзаменов нет"),
      el("div", null, `В файлах экзаменов на сайте ВолгГТУ ${who} нет.`));
    const back = el("button", "close-btn", "Показать пары");
    back.onclick = () => pickMode("lessons");
    empty.append(back);
    $("view").replaceChildren(empty);
    return true;
  }
  if (state.tab === "list") renderExamList();
  else renderCalendar();
  return true;
}

/* Экзамены в том виде, в каком календарь ждёт пары: месяцы от первого до
   последнего экзамена и указатель «дата -> id». */
function examCalendar() {
  const index = {};
  const lessons = new Map();
  currentExams().exams.forEach((exam) => {
    if (!exam.date) return;
    (index[exam.date] = index[exam.date] || []).push(exam.id);
    lessons.set(exam.id, Object.assign({ type: "exam" }, exam));
  });
  const days = Object.keys(index).sort();
  const months = [];
  if (days.length) {
    let [year, month] = days[0].split("-").map(Number);
    const last = days[days.length - 1].slice(0, 7);
    while (iso(year, month, 1).slice(0, 7) <= last) {
      months.push({ year, month, name: MONTHS_NOM[month - 1] });
      month += 1;
      if (month > 12) { month = 1; year += 1; }
    }
  }
  return { months, index, lessons, today: mskNow().day };
}

/* ── вкладка «Календарь» ─────────────────────────────────────────── */

function renderCalendar() {
  const view = $("view");
  const emode = examMode();
  const wrap = el("div", `cal${emode ? " exams" : ""}`);
  const data = emode ? examCalendar() : current();
  const lessons = emode ? data.lessons : currentLessons();
  const index = data.index;
  const today = emode ? data.today : data.semester.today;

  data.months.forEach((month) => {
    const card = el("div", "month");
    const head = el("div", "month-head");

    const first = new Date(Date.UTC(month.year, month.month - 1, 1));
    const daysInMonth = new Date(Date.UTC(month.year, month.month, 0)).getUTCDate();
    let busyCount = 0;
    for (let d = 1; d <= daysInMonth; d++) {
      if (index[iso(month.year, month.month, d)]) busyCount++;
    }

    head.append(el("span", "name", month.name), el("span", "year", String(month.year)),
      el("span", "busy", `${busyCount} занято`));
    card.append(head);

    const dowRow = el("div", "dow-row");
    DOW.forEach((label, i) => dowRow.append(el("div", i > 4 ? "weekend" : null, label)));
    card.append(dowRow);

    const cells = el("div", "cells");
    const lead = (first.getUTCDay() + 6) % 7;
    for (let i = 0; i < lead; i++) cells.append(el("div", "cell pad"));

    for (let d = 1; d <= daysInMonth; d++) {
      const key = iso(month.year, month.month, d);
      const ids = index[key] || [];
      const isSunday = new Date(Date.UTC(month.year, month.month - 1, d)).getUTCDay() === 0;
      const classes = ["cell"];
      if (ids.length) classes.push("busy");
      else if (isSunday) classes.push("sun");
      if (key === today) classes.push("today");

      const cell = el("button", classes.join(" "));
      cell.append(el("div", "num", String(d)));

      if (ids.length) {
        const dots = el("div", "cell-dots");
        ids.map((id) => lessons.get(id)).filter(Boolean)
          .sort((a, b) => TYPE_ORDER.indexOf(a.type) - TYPE_ORDER.indexOf(b.type))
          .forEach((lesson) => {
            const dot = el("span");
            dot.style.background = paint(lesson.type).color;
            dots.append(dot);
          });
        cell.append(dots);
      }
      cell.onclick = () => {
        haptic();
        if (emode) openExamDaySheet(key, ids.map((id) => lessons.get(id)));
        else openDaySheet(key, ids);
      };
      cells.append(cell);
    }
    card.append(cells);
    wrap.append(card);
  });

  wrap.append(el("div", "foot", emode ? "один кружок — один экзамен"
    : "один кружок — одна пара, цвет — тип занятия"));
  view.replaceChildren(wrap);
}

/* ── шторки ──────────────────────────────────────────────────────── */

function openSheet(build) {
  const root = $("sheet-root");
  root.hidden = false;
  root.replaceChildren();

  const scrim = el("div", "scrim");
  scrim.onclick = closeSheet;
  const sheet = el("div", "sheet");
  sheet.append(el("div", "grabber"));
  build(sheet);

  const close = el("button", "close-btn", "Закрыть");
  close.onclick = closeSheet;
  sheet.append(close);

  root.append(scrim, sheet);
  state.sheet = true;
  syncBackButton();
}

/* Кнопка «Назад» Telegram закрывает верхний слой: сначала напоминание,
   потом шторку, а без шторки в режиме преподавателя — возвращает к своей
   группе. Обработчик один — в boot(). */
function syncBackButton() {
  if (state.layer || state.sheet || teacherMode()) tg?.BackButton?.show?.();
  else tg?.BackButton?.hide?.();
}

function goBack() {
  if (state.layer) state.layer();
  else if (state.sheet) closeSheet();
  else if (teacherMode()) clearTeacher();
  else tg?.close?.();
}

function closeSheet() {
  // Слой напоминания живёт поверх шторки — без неё он висел бы без владельца.
  if (state.layer) state.layer();
  // Поле заметки исчезает вместе со шторкой, и blur в этот момент приходит не
  // во всех браузерах — забираем текст сами, пока элемент ещё на месте.
  const input = document.querySelector(".note-input");
  if (input && input.dataset.lesson) {
    saveNote(Number(input.dataset.lesson), input.dataset.date, input.value);
  }
  $("sheet-root").hidden = true;
  $("sheet-root").replaceChildren();
  state.sheet = null;
  syncBackButton();
}

/* Даты занятия и заметка на выбранную дату — сердце шторки пары.

   Дата выбирается чипом: по умолчанию ближайшая будущая (а если занятия
   кончились — последняя). На чипах с заметкой стоит точка, так что видно,
   где что записано, не перебирая даты по одной.

   Заметка сохраняется, когда человек уходит из поля: на каждый набранный
   символ ходить на сервер незачем. Шторка закрывается — правка тоже
   сохраняется (см. closeSheet).

   Выбранная дата своя у каждой шторки: открыли другую пару — снова её
   ближайшая дата, а не та, что выбирали у прошлой. */
function datesAndNote(lesson) {
  const box = el("div", "dates-note");
  const dates = lesson.dates;
  // «сегодня» по часам устройства: в кэше может лежать вчерашнее
  const today = localIso();
  let picked = dates.find((day) => day >= today) || dates[dates.length - 1];
  let editing = false;

  const cap = el("div", "sheet-cap");
  cap.append(el("span", null, "ДАТЫ ЗАНЯТИЙ"), el("span", "cap-note", "выберите дату"));
  const chips = el("div", "chips");
  const editor = el("div", "note-editor");

  const paintChips = () => {
    chips.replaceChildren();
    dates.forEach((iso) => {
      const on = iso === picked;
      const chip = el("button", `chip pick${on ? " on" : ""}`, shortDate(iso));
      // точка и у даты с одним напоминанием: оно тоже записано
      if (noteFor(lesson.id, iso) || remindFor(lesson.id, iso)) {
        chip.append(el("span", "chip-dot"));
      }
      chip.onclick = () => {
        haptic();
        picked = iso;
        editing = false;
        paintChips();
        paintEditor();
      };
      chips.append(chip);
    });
  };

  const paintEditor = () => {
    editor.replaceChildren();
    const iso = picked;
    const text = noteFor(lesson.id, iso);

    if (!text && !editing && !remindFor(lesson.id, iso)) {
      const add = el("button", "note-add");
      add.append(el("span", "plus", "+"), el("span", "label", "Заметка"),
        el("span", "when", shortDate(iso)));
      add.onclick = () => { haptic(); editing = true; paintEditor(); };
      editor.append(add);
      return;
    }

    const head = el("div", "sheet-cap");
    head.append(el("span", null, `ЗАМЕТКА НА ${shortDate(iso)}`));
    if (text) {
      const drop = el("button", "note-drop", "Удалить");
      drop.onclick = () => {
        haptic();
        editing = false;
        saveNote(lesson.id, iso, "");
        paintChips();
        paintEditor();
      };
      head.append(drop);
    }
    editor.append(head);

    const bell = el("button", "rem-row");
    const at = remindFor(lesson.id, iso);
    const dot = el("span", `rem-dot${at ? " on" : ""}`);
    const when = el("span", `rem-when${at ? " on" : ""}`, remindLabel(at));
    bell.append(dot, el("span", "rem-label", "Напоминание"), when, el("span", "chev"));
    bell.onclick = () => {
      haptic();
      openRemindSheet(lesson, iso, () => { paintChips(); paintEditor(); });
    };

    if (editing) {
      const input = el("textarea", "note-input");
      input.value = text;
      input.rows = 3;
      input.maxLength = 500;
      input.placeholder = "Что принести, что сдать, ссылки…";
      // сервер узнаёт о правке отсюда и из closeSheet — по этим данным
      input.dataset.lesson = lesson.id;
      input.dataset.date = iso;
      // Сохраняем сразу, а перерисовываем после тапа, которым ушли из поля:
      // blur приходит посреди этого тапа, и пересозданные чипы и кнопка
      // «Напоминание» исчезали из-под пальца — тап терялся.
      input.onblur = () => {
        editing = false;
        saveNote(lesson.id, iso, input.value);
        afterTap(() => {
          if (editing || !editor.isConnected) return;  // тап сам открыл поле заново
          paintChips();
          paintEditor();
        });
      };
      editor.append(input);
      setTimeout(() => input.focus(), 60);
    } else {
      const view = el("button", "note-view", text || "Заметка пустая — тап, чтобы написать");
      if (!text) view.classList.add("empty");
      view.onclick = () => { haptic(); editing = true; paintEditor(); };
      editor.append(view);
    }
    editor.append(bell);
  };

  paintChips();
  paintEditor();
  box.append(cap, chips, editor);
  return box;
}

/* ── напоминание о заметке ───────────────────────────────────────── */

/* Шторка напоминания — второй слой поверх шторки пары, как в макете.
   Собственный корень: обычная шторка в приложении одна, и открыть поверх неё
   вторую иначе нельзя.

   Время выбирается так же, как в макете: сначала пресеты «за сколько до
   пары», а если нужно иначе — раскрываются календарь и колёса часов с
   минутами. На сервер значение уходит при закрытии: крутя колесо, человек
   перебирает десяток значений, и слать каждое незачем. */

const REM_PRESETS = [[0, "В день пары"], [1, "За 1 день"], [3, "За 3 дня"], [7, "За неделю"]];
const MONTHS_NOM = ["Январь", "Февраль", "Март", "Апрель", "Май", "Июнь",
  "Июль", "Август", "Сентябрь", "Октябрь", "Ноябрь", "Декабрь"];

const dayShift = (isoDate, days) => {
  const at = new Date(isoDate + "T00:00:00Z");
  at.setUTCDate(at.getUTCDate() - days);
  return at.toISOString().slice(0, 10);
};
const daysBetween = (fromIso, toIso) =>
  Math.round((Date.parse(toIso + "T00:00:00Z") - Date.parse(fromIso + "T00:00:00Z")) / 864e5);

/* «за 1 день», «в день пары», «после пары» — подпись к выбранному сдвигу. */
function shiftWord(days) {
  if (days < 0) return "после пары";
  if (days === 0) return "в день пары";
  return `за ${days} ${plural(days, "день", "дня", "дней")}`;
}

/* Время напоминания — московское: так его читает и показывает бот (TZ в
   образе), и так живёт университет. Часы устройства тут не годятся: у
   человека в другом поясе «через полчаса» на телефоне оказывалось прошлым
   для бота, и он отказывал. Без поддержки поясов в Intl — часы устройства. */
const MSK_PARTS = (() => {
  try {
    return new Intl.DateTimeFormat("en-CA", {
      timeZone: "Europe/Moscow", year: "numeric", month: "2-digit", day: "2-digit",
      hour: "2-digit", minute: "2-digit", hourCycle: "h23",
    });
  } catch (err) {
    return null;
  }
})();

/* «Сейчас» по Москве -> { day: "2026-10-04", hour: 14, minute: 5 }. */
function mskNow() {
  const at = new Date();
  if (MSK_PARTS) {
    const p = {};
    for (const part of MSK_PARTS.formatToParts(at)) p[part.type] = part.value;
    return { day: `${p.year}-${p.month}-${p.day}`, hour: Number(p.hour), minute: Number(p.minute) };
  }
  return { day: localIso(), hour: at.getHours(), minute: at.getMinutes() };
}

/* «Сейчас» в том же виде, что и время напоминания: «2026-10-04T14:05».
   Сравнивается строкой — формат одинаковый. */
const nowStamp = () => {
  const now = mskNow();
  return `${now.day}T${String(now.hour).padStart(2, "0")}:`
    + String(now.minute).padStart(2, "0");
};

/* Время по умолчанию для нового напоминания: накануне пары в 09:00. Если
   оно уже прошло — ближайший целый час сегодня, а после 23:00 — завтра в
   09:00. Прошедшее время не предлагаем: напоминание ушло бы сразу же. */
function defaultRemind(isoDate) {
  const eve = dayShift(isoDate, 1) + "T09:00";
  if (eve > nowStamp()) return eve;
  const now = mskNow();
  const hour = now.hour + 1;
  if (hour <= 23) return `${now.day}T${String(hour).padStart(2, "0")}:00`;
  return dayShift(now.day, -1) + "T09:00";
}

function openRemindSheet(lesson, isoDate, done) {
  const saved = remindFor(lesson.id, isoDate);
  const start = saved || defaultRemind(isoDate);
  let day = start.split("T")[0];
  let time = start.slice(11, 16);
  let pane = null;                        // раскрытая панель: date | time
  let month = day.slice(0, 7);            // месяц календаря

  const root = el("div", "sheet-root layer");
  document.body.append(root);
  const scrim = el("div", "scrim");
  const sheet = el("div", "sheet rem-sheet");
  root.append(scrim, sheet);

  const close = () => {
    root.remove();
    state.layer = null;
    syncBackButton();
  };
  const finish = (at) => {
    close();
    saveRemind(lesson.id, isoDate, at);
    done();
  };
  // Тап мимо листа и «Назад» — отмена: сохраняется только кнопкой «Готово».
  // Иначе случайный тап по фону ставил напоминание на время по умолчанию.
  scrim.onclick = close;
  state.layer = close;
  syncBackButton();

  /* Месяц целиком: по нему выбирают день, не попавший в пресеты. */
  function calendarPane() {
    const box = el("div", "rem-pane");
    const [year, mon] = month.split("-").map(Number);

    const head = el("div", "rem-cal-head");
    head.append(el("span", "name", MONTHS_NOM[mon - 1]), el("span", "year mono", String(year)));
    const step = (delta) => {
      month = new Date(Date.UTC(year, mon - 1 + delta, 1)).toISOString().slice(0, 7);
      draw();
    };
    const prev = el("button", "rem-arrow prev");
    prev.onclick = () => { haptic(); step(-1); };
    const next = el("button", "rem-arrow next");
    next.onclick = () => { haptic(); step(1); };
    head.append(prev, next);
    box.append(head);

    const dows = el("div", "rem-dow");
    DOW.forEach((label, i) => dows.append(el("div", i > 4 ? "weekend" : null, label)));
    box.append(dows);

    const cells = el("div", "rem-cells");
    const lead = (new Date(Date.UTC(year, mon - 1, 1)).getUTCDay() + 6) % 7;
    for (let i = 0; i < lead; i++) cells.append(el("div", "rem-cell pad"));
    const total = new Date(Date.UTC(year, mon, 0)).getUTCDate();
    for (let d = 1; d <= total; d++) {
      const key = iso(year, mon, d);
      // не «lesson»: этот класс занят карточкой пары и сделал бы ячейку flex
      const marks = (key === day ? " on" : "") + (key === isoDate ? " lesson-day" : "");
      const cell = el("button", "rem-cell" + marks, String(d));
      cell.onclick = () => { haptic(); day = key; draw(); };
      cells.append(cell);
    }
    box.append(cells);

    const jump = el("div", "rem-jump");
    const toLesson = el("button", null, "День пары");
    toLesson.onclick = () => { haptic(); day = isoDate; month = isoDate.slice(0, 7); draw(); };
    const toToday = el("button", "accent", "Сегодня");
    toToday.onclick = () => {
      haptic();
      day = mskNow().day;
      month = day.slice(0, 7);
      draw();
    };
    jump.append(toLesson, toToday);
    box.append(jump);
    return box;
  }

  /* Часы и минуты колёсами: тап по значению подводит его в середину. */
  function timePane() {
    const box = el("div", "rem-pane rem-time");
    box.append(el("div", "rem-time-band"));
    const hh = Number(time.slice(0, 2));
    const mm = Number(time.slice(3, 5));

    const wheel = (values, chosen, onPick) => {
      const frame = el("div", "wheel");
      const strip = el("div", "wheel-strip");
      const at = values.indexOf(chosen);
      strip.style.transform = `translateY(${54 - at * 36}px)`;
      values.forEach((value, index) => {
        const dist = Math.abs(index - at);
        const item = el("button", `wheel-item${dist === 0 ? " on" : ""}`,
          String(value).padStart(2, "0"));
        item.style.opacity = dist === 0 ? 1 : dist === 1 ? 0.75 : 0.4;
        item.onclick = () => { haptic(); onPick(value); };
        strip.append(item);
      });
      frame.append(strip);
      return frame;
    };

    const hours = Array.from({ length: 24 }, (_, h) => h);
    const mins = Array.from({ length: 12 }, (_, i) => i * 5);
    box.append(
      wheel(hours, hh, (h) => {
        time = String(h).padStart(2, "0") + time.slice(2);
        draw();
      }),
      el("div", "wheel-colon", ":"),
      wheel(mins, mm - (mm % 5), (m) => {
        time = time.slice(0, 3) + String(m).padStart(2, "0");
        draw();
      }),
    );
    return box;
  }

  function draw() {
    sheet.replaceChildren(el("div", "grabber"));

    const head = el("div", "rem-head");
    head.append(el("div", "title", "Напоминание"),
      el("div", "sub", `${lesson.title} · ${shortDate(isoDate)}, ${lesson.start}`));
    sheet.append(head);

    const presets = el("div", "rem-presets");
    const now = nowStamp();
    REM_PRESETS.forEach((preset) => {
      const on = day === dayShift(isoDate, preset[0]);
      // пресет, который с выбранным временем уже в прошлом, приглушён
      const gone = `${dayShift(isoDate, preset[0])}T${time}` <= now;
      const btn = el("button", `rem-preset${on ? " on" : ""}${gone ? " past" : ""}`, preset[1]);
      btn.onclick = () => {
        haptic();
        day = dayShift(isoDate, preset[0]);
        month = day.slice(0, 7);
        draw();
      };
      presets.append(btn);
    });
    sheet.append(presets);

    const card = el("div", "rem-card");
    const dateRow = el("button", "rem-pick");
    dateRow.append(el("span", "label", "Дата"),
      el("span", `chip mono${pane === "date" ? " on" : ""}`, shortDate(day)));
    dateRow.onclick = () => { haptic(); pane = pane === "date" ? null : "date"; draw(); };
    card.append(dateRow);
    if (pane === "date") card.append(calendarPane());

    const timeRow = el("button", "rem-pick");
    timeRow.append(el("span", "label", "Время"),
      el("span", `chip mono${pane === "time" ? " on" : ""}`, time));
    timeRow.onclick = () => { haptic(); pane = pane === "time" ? null : "time"; draw(); };
    card.append(timeRow);
    if (pane === "time") card.append(timePane());
    sheet.append(card);

    const past = `${day}T${time}` <= now;
    const sum = el("div", `rem-sum${past ? " past" : ""}`);
    sum.append(el("span", "dot"), el("span", null, past
      ? `${shortDate(day)} в ${time} уже прошло — выберите время позже`
      : `Напомним ${shortDate(day)} в ${time} · ${shiftWord(daysBetween(day, isoDate))}`));
    sheet.append(sum);

    // В прошлое напоминание не ставим: бот отправил бы его сразу же.
    const ok = el("button", "close-btn", "Готово");
    ok.disabled = past;
    ok.onclick = () => { haptic(); finish(day + "T" + time); };
    sheet.append(ok);

    if (saved) {
      const drop = el("button", "rem-delete", "Удалить напоминание");
      drop.onclick = () => { haptic(); finish(""); };
      sheet.append(drop);
    }
  }

  draw();
}

function openLessonSheet(lesson) {
  openSheet((sheet) => {
    const tags = el("div", "sheet-tags");
    const badge = el("span", "type-badge", paint(lesson.type).label);
    badge.style.background = paint(lesson.type).color;
    badge.style.padding = "3px 6px";
    badge.style.borderRadius = "6px";
    tags.append(badge, el("span", "sheet-when",
      `неделя ${lesson.week} · ${DOW_FULL[lesson.weekday - 1]}`));
    sheet.append(tags, el("div", "sheet-title", lesson.title));

    const facts = el("div", "facts");
    const timeFact = el("div", "fact");
    timeFact.append(el("div", "cap", "ВРЕМЯ"),
      el("div", "val mono", `${lesson.start} – ${lesson.end}`),
      el("div", "sub mono", `пары ${lesson.slot}`));
    const roomFact = el("div", "fact");
    // у преподавателя под аудиторией — все группы пары, без сокращения
    roomFact.append(el("div", "cap", "АУДИТОРИЯ"),
      el("div", "val", lesson.room || "—"),
      el("div", "sub", lesson.groups ? lesson.groups.join(", ") : lesson.teacher || ""));
    facts.append(timeFact, roomFact);
    sheet.append(facts);

    const own = noteLessonOf(lesson);
    if (lesson.dates.length && own) {
      sheet.append(datesAndNote(own));
    } else if (lesson.dates.length) {
      // пара чужой группы: даты показываем, а заметку вешать не на что —
      // заметки живут на расписании своей группы
      const cap = el("div", "sheet-cap");
      cap.append(el("span", null, "ДАТЫ ЗАНЯТИЙ"),
        el("span", "cap-note", "заметки — к парам своей группы"));
      const chips = el("div", "chips");
      lesson.dates.forEach((iso) => chips.append(el("span", "chip", shortDate(iso))));
      sheet.append(cap, chips);
    } else {
      // дат нет — вешать заметку не на что, показываем только текст из файла
      sheet.append(el("div", "sheet-cap", "ДАТЫ ЗАНЯТИЙ"));
      const chips = el("div", "chips");
      chips.append(el("span", "chip", lesson.note || "нет данных"));
      sheet.append(chips);
    }

    if (lesson.note) {
      sheet.append(el("div", "sheet-cap", "В ФАЙЛЕ РАСПИСАНИЯ"));
      sheet.append(el("div", "lesson-dates", lesson.note));
    }
  });
}

function openExamSheet(exam) {
  openSheet((sheet) => {
    const tags = el("div", "sheet-tags");
    const badge = el("span", "type-badge", paint("exam").label);
    badge.style.background = paint("exam").color;
    badge.style.padding = "3px 6px";
    badge.style.borderRadius = "6px";
    tags.append(badge, el("span", "sheet-when", exam.date
      ? `${dayMonth(exam.date)} · ${DOW_FULL[dowOf(exam.date)]}`
      : `дата в файле: ${exam.date_text || "не указана"}`));
    sheet.append(tags, el("div", "sheet-title", exam.title));

    const facts = el("div", "facts");
    const timeFact = el("div", "fact");
    timeFact.append(el("div", "cap", "НАЧАЛО"), el("div", "val mono", exam.start || "—"),
      el("div", "sub", exam.start ? (exam.date ? daysAhead(exam.date) : "")
        : "в файле не указано"));
    const roomFact = el("div", "fact");
    roomFact.append(el("div", "cap", "АУДИТОРИЯ"), el("div", "val", exam.room || "—"));
    facts.append(timeFact, roomFact);
    sheet.append(facts);

    if (exam.teacher) {
      sheet.append(el("div", "sheet-cap", "ПРЕПОДАВАТЕЛЬ"), el("div", "exam-who", exam.teacher));
    }
    if (exam.groups?.length) {
      const chips = el("div", "chips");
      exam.groups.forEach((group) => chips.append(el("span", "chip", group)));
      sheet.append(el("div", "sheet-cap", "ГРУППЫ"), chips);
    }
  });
}

function openExamDaySheet(day, exams) {
  openSheet((sheet) => {
    const head = el("div", "sheet-day-head");
    head.append(el("span", "title", dayMonth(day)), el("span", "dow", DOW_FULL[dowOf(day)]));
    if (exams.length) head.append(el("span", "week", daysAhead(day)));
    sheet.append(head);
    if (!exams.length) {
      sheet.append(el("div", "free-day", "Экзаменов нет"));
      return;
    }
    const list = el("div", "sheet-list");
    exams.forEach((exam) => list.append(examSlot(exam, "div")));
    sheet.append(list);
  });
}

function openDaySheet(isoDate, ids) {
  const lessons = ids.map((id) => currentLessons().get(id)).filter(Boolean)
    .sort((a, b) => a.start.localeCompare(b.start));
  const [y, m, d] = isoDate.split("-").map(Number);
  const dow = new Date(Date.UTC(y, m - 1, d)).getUTCDay();

  openSheet((sheet) => {
    const head = el("div", "sheet-day-head");
    head.append(el("span", "title", `${d} ${MONTHS_GEN[m - 1]}`),
      el("span", "dow", DOW_FULL[(dow + 6) % 7]));
    if (lessons.length) head.append(el("span", "week", `Неделя ${lessons[0].week}`));
    sheet.append(head);

    if (!lessons.length) {
      sheet.append(el("div", "free-day", "Пар нет — свободный день"));
      return;
    }
    const list = el("div", "sheet-list");
    lessons.forEach((lesson) => {
      const row = el("div", "sheet-lesson");
      row.style.background = paint(lesson.type).tint;

      const time = el("div", "slot-time");
      time.append(el("div", "start", lesson.start), el("div", "end", lesson.end),
        el("div", "num", lesson.slot));

      const bar = el("div", "lesson-bar");
      bar.style.background = paint(lesson.type).color;

      const main = el("div", "lesson-main");
      main.append(el("div", "lesson-title", lesson.title));
      const meta = el("div", "lesson-meta");
      const badge = el("span", "type-badge", paint(lesson.type).label);
      badge.style.background = paint(lesson.type).color;
      meta.append(badge);
      if (lesson.room) meta.append(el("span", "lesson-room", lesson.room));
      if (whoOf(lesson)) meta.append(el("span", "lesson-teacher", whoOf(lesson)));
      main.append(meta);

      const own = noteLessonOf(lesson);
      const note = own ? noteAt(own.id, isoDate) : null;
      if (note) main.append(noteLine("", note.text, note.remind));

      row.append(time, bar, main);
      list.append(row);
    });
    sheet.append(list);
  });
}

/* ── вкладка «Настройки» ─────────────────────────────────────────── */

/* Уровень -> факультет -> курс — это и есть конкретный файл на сайте
   ВолгГТУ. Выбрали курс — бот скачивает файл и разбирает его, после чего
   в строке «Группа» появляются группы именно из этого файла. */

async function loadSettings() {
  state.settings = await api("/api/settings", { timeout: SETTINGS_TIMEOUT_MS });
  const picked = state.settings.selected;
  state.level = state.level || picked.level || state.settings.levels[0]?.key || "";
  if (picked.url) state.groups[picked.url] = state.settings.groups;
  // Открытая сейчас группа — она же последняя на своём уровне: её могли выбрать
  // с другого устройства или ещё до того, как выбор стал запоминаться.
  if (picked.level && picked.group_id) {
    rememberPick(picked.level, {
      faculty: picked.faculty, url: picked.url, id: picked.group_id, name: picked.group_name,
    });
  }
}

/* ── выбор на каждом уровне образования ────────────────────────────

   Бакалавриат и магистратура помнят свой факультет, курс и группу порознь:
   заглянул на другой уровень поискать чужую группу — своя на прежнем месте.
   Вместе с уровнем открывается и его группа: на главной сразу её расписание.
   На уровне, где ещё ничего не выбирали, открытая группа остаётся прежней. */
const pickKey = (level) => `pick_${level}`;
const pickOf = (level) => state[pickKey(level)] || null;
const validPick = (pick) => !!pick && typeof pick === "object"
  && Number.isInteger(pick.id) && !!pick.name && !!pick.url;

function rememberPick(level, pick) {
  const key = pickKey(level);
  if (!PICK_KEYS.includes(key) || !validPick(pick)
      || JSON.stringify(pick) === JSON.stringify(state[key])) return;
  state[key] = pick;
  writeJson(key, pick);
  pushPrefs(key);
}

/* Что открыто на экране настроек: сначала запомненное на этом уровне, а если
   там ещё ничего не выбирали — первый факультет без курса. */
function browsing() {
  const level = state.level;
  if (!state.browse[level]) {
    const pick = pickOf(level);
    state.browse[level] = pick
      ? { faculty: pick.faculty, url: pick.url }
      : { faculty: facultiesOf(level)[0]?.key || "", url: "" };
  }
  return state.browse[level];
}

function pickLevel(level) {
  haptic();
  // Недосмотренное на прежнем уровне сбрасываем до его группы, если она есть
  if (level !== state.level && pickOf(state.level)) delete state.browse[state.level];
  state.level = level;
  render();
  const pick = pickOf(level);
  if (pick && pick.id !== state.settings.selected.group_id) pickGroup(pick, { stay: true });
}

const levelsOf = () => state.settings?.levels || [];
const facultiesOf = (levelKey) =>
  levelsOf().find((l) => l.key === levelKey)?.faculties || [];
const currentFaculty = () =>
  facultiesOf(state.level).find((f) => f.key === browsing().faculty) || null;
const currentFiles = () => currentFaculty()?.files || [];
const currentFile = () =>
  currentFiles().find((f) => f.url === browsing().url) || null;

function statusLine(file) {
  if (!file) return "";
  if (file.status === "error") return `не загрузилось: ${file.message}`;
  if (file.status === "ok") {
    const when = file.updated ? `, обновлено ${file.updated}` : "";
    return `${groupsWord(file.groups)}, ${pluralPairs(file.lessons).toLowerCase()}${when}`;
  }
  return "ещё не загружено";
}

function settingsRow(label, value, hint, onClick) {
  const row = el("button", "set-row");
  const left = el("div", "set-row-main");
  left.append(el("div", "label", label));
  if (hint) left.append(el("div", "hint", hint));
  row.append(left, el("div", "value", value || "не выбрано"), el("span", "chev"));
  row.onclick = () => { haptic(); onClick(); };
  return row;
}

/* Пункт «Уведомления»: писать ли в чат, когда расписание группы изменилось.

   Хранится у бота, а не в localStorage: сообщение отправляет он сам, и знать
   об отказе должен он же. Значение приходит в /api/settings. */
function notifyCard() {
  const card = el("div", "set-card");
  card.append(el("div", "set-cap", "УВЕДОМЛЕНИЯ"));
  const on = state.settings.notify !== false;

  const seg = el("div", "seg");
  [[true, "Включены"], [false, "Выключены"]].forEach(([value, label]) => {
    const btn = el("button", on === value ? "on" : null, label);
    btn.onclick = () => {
      haptic();
      state.settings.notify = value;
      render();
      api("/api/notify", { method: "POST", body: JSON.stringify({ on: value }) })
        .catch(() => {
          // не сохранилось — возвращаем переключатель туда, где он был
          state.settings.notify = !value;
          render();
        });
    };
    seg.append(btn);
  });
  card.append(seg);

  card.append(el("div", "set-hint", on
    ? "Бот напишет, когда учебный отдел перевыложит файл и в расписании группы "
      + "что-то изменится: новая пара, другая аудитория или преподаватель."
    : "Бот молчит об изменениях. Расписание в приложении всё равно обновляется само."));
  return card;
}

function renderSettings() {
  const view = $("view");
  const wrap = el("div", "set");
  const settings = state.settings;

  if (!settings) {
    view.replaceChildren(loadingBox("Читаем каталог сайта…"));
    return;
  }
  // Идёт выбор файла или группы — экран держит загрузку, даже если его
  // перерисовал кто-то посторонний (пришли заметки, настройки от бота).
  if (state.busy) {
    view.replaceChildren(loadingBox(state.busy));
    return;
  }

  const levelCard = el("div", "set-card");
  levelCard.append(el("div", "set-cap", "УРОВЕНЬ ОБРАЗОВАНИЯ"));
  const seg = el("div", "seg");
  levelsOf().forEach((level) => {
    const btn = el("button", state.level === level.key ? "on" : null, level.title);
    btn.onclick = () => pickLevel(level.key);
    seg.append(btn);
  });
  levelCard.append(seg);
  wrap.append(levelCard);

  const faculty = currentFaculty();
  const file = currentFile();
  const selected = settings.selected;
  // Группа, запомненная на этом уровне, — если открыт именно её курс.
  const pick = pickOf(state.level);
  const own = pick && file && pick.url === file.url ? pick : null;
  // На главной при этом может быть расписание другой группы — так и пишем.
  const other = selected.group_id && selected.group_id !== own?.id ? selected.group_name : "";

  const rows = el("div", "set-card set-rows");
  // Подписи есть только у курса: там видно, загружен ли файл и когда обновлялся.
  // Полное название факультета и число групп повторяют то, что и так на виду.
  rows.append(settingsRow("Факультет", faculty ? faculty.short : "", "",
    () => openPicker("faculty")));
  rows.append(settingsRow("Курс", file ? file.title : "", statusLine(file),
    () => openPicker("course")));
  rows.append(settingsRow("Группа", own ? own.name : "",
    other ? `сейчас открыта ${other}` : "",
    () => {
      // список групп запомненного курса в этот запуск ещё не читали
      if (file && !state.groups[file.url]) pickFile(file);
      else openPicker("group");
    }));
  wrap.append(rows);

  wrap.append(notifyCard());

  const note = el("div", "set-note");
  note.append(el("div", null, "Расписание с сайта ВолгГТУ, обновляется само."));
  const link = el("a", null, "раздел расписаний на сайте");
  link.href = SOURCE_URL;
  link.target = "_blank";
  link.rel = "noopener";
  note.append(link);
  wrap.append(note);

  view.replaceChildren(wrap);
}

function optionNode(label, sub, selected, onClick) {
  const btn = el("button", `opt${selected ? " on" : ""}`);
  const text = el("span", "opt-text");
  text.append(el("span", "opt-label", label));
  if (sub) text.append(el("span", "opt-sub", sub));
  btn.append(text, el("span", "opt-ring"));
  btn.onclick = onClick;
  return btn;
}

function openPicker(kind) {
  const settings = state.settings;
  // пока выбор файла или группы в пути, второй не начинаем
  if (!settings || state.busy) return;

  const build = (sheet) => {
    let title = "";
    const list = el("div", "opt-list");

    if (kind === "faculty") {
      title = "Факультет";
      facultiesOf(state.level).forEach((f) => {
        list.append(optionNode(f.short, f.title, f.key === browsing().faculty, () => {
          haptic("medium");
          browsing().faculty = f.key;
          closeSheet();
          render();
        }));
      });
    }

    if (kind === "course") {
      title = "Курс";
      currentFiles().forEach((f) => {
        list.append(optionNode(f.title, statusLine(f), f.url === browsing().url,
          () => { haptic("medium"); closeSheet(); pickFile(f); }));
      });
    }

    if (kind === "group") {
      title = "Группа";
      const groups = state.groups[currentFile()?.url] || [];
      if (!groups.length) {
        list.append(el("div", "free-day", "Сначала выберите курс — бот загрузит файл расписания."));
      }
      groups.forEach((g) => {
        list.append(optionNode(g.name, "", g.id === pickOf(state.level)?.id,
          () => { haptic("medium"); closeSheet(); pickGroup(g); }));
      });
    }

    sheet.append(el("div", "sheet-title", title), list);
  };

  openSheet(build);
}

/* Шторка выбора преподавателя — из макета: поиск сверху, список с кружком
   выбора справа. Открывается теми, кто ведёт у своей группы; поиск идёт по
   всем преподавателям всех файлов сайта — по фамилии или по предмету. */
const SEARCH_LIMIT = 60;
const fold = (value) => (value || "").toLowerCase().replace(/ё/g, "е");

/* Предмет ищется с начала слова: иначе «иван» находил «обслуживание» и
   список заполнялся посторонними. Запрос из нескольких слов — фразой. */
function subjectHit(subject, query) {
  const text = fold(subject);
  if (query.includes(" ")) return text.includes(query);
  return text.split(/[^a-zа-я0-9]+/).some((word) => word.startsWith(query));
}

function openTeacherPicker() {
  openSheet((sheet) => {
    sheet.append(el("div", "sheet-title", "Преподаватель"));

    const search = el("label", "search");
    const icon = el("span", "search-icon");
    icon.innerHTML = ICON_SEARCH;
    const input = el("input");
    input.type = "search";
    input.placeholder = "Фамилия или предмет";
    input.autocomplete = "off";
    input.enterKeyHint = "search";
    // Enter только прячет клавиатуру: список и так фильтруется на ходу
    input.onkeydown = (event) => { if (event.key === "Enter") input.blur(); };
    search.append(icon, input);

    const list = el("div", "opt-list");
    sheet.append(search, list);

    const subOf = (teacher) => [pluralPairs(teacher.count).toLowerCase(),
      teacher.subjects.join(", ")].filter(Boolean).join(" · ");
    const option = (teacher) => optionNode(teacher.name, subOf(teacher),
      teacher.name === state.teacher, () => {
        closeSheet();
        if (teacher.name !== state.teacher) pickTeacher(teacher.name);
      });

    const paintList = () => {
      list.replaceChildren();
      const box = state.teachers;
      if (!box) {
        list.append(loadingBox("Читаем список преподавателей…"));
        return;
      }
      const query = fold(input.value.trim());

      if (!query) {
        // Открытый сейчас преподаватель может вести не у своей группы —
        // тогда он наверху отдельной строкой, чтобы было видно, кто выбран.
        const open = state.teacher && !box.mine.some((t) => t.name === state.teacher)
          ? box.teachers.find((t) => t.name === state.teacher) : null;
        if (open) list.append(el("div", "opt-cap", "ОТКРЫТ СЕЙЧАС"), option(open));
        if (box.mine.length) {
          list.append(el("div", "opt-cap", `ВЕДУТ У ГРУППЫ ${box.group}`));
          box.mine.forEach((teacher) => list.append(option(teacher)));
        }
        list.append(el("div", "opt-hint", box.mine.length
          ? "Остальных ищите по фамилии: в списке преподаватели всех факультетов."
          : "Найдите преподавателя по фамилии или предмету: в списке все факультеты."));
        return;
      }

      const found = box.teachers.filter((teacher) => fold(teacher.name).includes(query)
        || teacher.subjects.some((subject) => subjectHit(subject, query)));
      // выше те, чья фамилия начинается с набранного
      found.sort((a, b) => (fold(b.name).startsWith(query) - fold(a.name).startsWith(query))
        || a.name.localeCompare(b.name, "ru"));
      list.append(el("div", "opt-cap", found.length
        ? `НАШЛИ ${found.length}` : "НИКОГО НЕ НАШЛИ"));
      found.slice(0, SEARCH_LIMIT).forEach((teacher) => list.append(option(teacher)));
      if (found.length > SEARCH_LIMIT) {
        list.append(el("div", "opt-hint", `Показаны первые ${SEARCH_LIMIT} — уточните запрос.`));
      }
    };

    input.oninput = () => { if (state.teachers) paintList(); };
    // Из кэша — сразу; сверка с сервером идёт следом и перерисовывает
    // список, только если справочник правда поменялся.
    let shown = !!cachedDirectory();
    if (shown) {
      try {
        paintList();
      } catch (err) {
        // кэш справочника уронил отрисовку — выбрасываем и ждём сервер
        console.error("кэш справочника не подошёл:", err);
        dropDirectory();
        state.teachers = null;
        shown = false;
        paintList();
      }
    } else {
      paintList();
    }
    loadTeachers()
      .then((changed) => { if (list.isConnected && (changed || !shown)) paintList(); })
      .catch((err) => {
        // без сети при списке из кэша молчим: он на экране, и им можно пользоваться
        if (!list.isConnected || shown) return;
        list.replaceChildren(el("div", "free-day",
          `Список не загрузился: ${explainFailure(err)}`));
      });
  });
}

/* Выбор курса. Сам выбор общий, у бота меняется только то, что файл
   теперь нужно держать загруженным; группа человека остаётся прежней, пока
   он не выберет новую (см. other в renderSettings). */
async function pickFile(file) {
  if (state.busy) return;
  state.busy = "Открываем файл расписания…";
  render();
  try {
    // Без повторов и с долгим таймаутом: незагруженный файл бот качает с
    // сайта прямо в этом запросе, и повтор начал бы скачивание заново.
    const resp = await api("/api/source", {
      method: "POST",
      body: JSON.stringify({ url: file.url }),
      timeout: SOURCE_TIMEOUT_MS,
    });
    // settings перечитываем целиком: у источника изменились статус и счётчики
    await loadSettings();
    browsing().url = resp.source.url;
    state.groups[resp.source.url] = resp.groups;
  } catch (err) {
    state.busy = "";
    if (state.tab === "settings") showError(explainFailure(err), () => pickFile(file));
    else showToast("Файл не открылся: " + explainFailure(err));
    return;
  }
  state.busy = "";
  render();
  // Шторку групп открываем, только если человек всё ещё в настройках и
  // поверх ничего нет: пока качался файл, он мог уйти на другой экран.
  if (state.groups[file.url]?.length && state.tab === "settings" && !state.sheet) {
    openPicker("group");
  }
}

/* stay — остаться в настройках: группа сменилась вместе с уровнем, и человек
   ещё выбирает. */
async function pickGroup(group, { stay = false } = {}) {
  if (state.busy) return;
  state.busy = stay ? `Открываем ${group.name}…` : "Сохраняем выбор группы…";
  // ответы, запрошенные до смены группы, на экран уже не нужны
  cancelSchedule();
  render();
  try {
    await api("/api/group", {
      method: "POST",
      body: JSON.stringify({ group_id: group.id }),
      retry: true,  // выбор — абсолютное значение, повтор безвреден
    });
  } catch (err) {
    state.busy = "";
    if (state.tab === "settings") showError(explainFailure(err), () => pickGroup(group, { stay }));
    else showToast("Группа не сохранилась: " + explainFailure(err));
    return;
  }
  state.busy = "";
  state.settings.selected.group_id = group.id;
  state.settings.selected.group_name = group.name;
  rememberPick(state.level, {
    faculty: browsing().faculty, url: browsing().url, id: group.id, name: group.name,
  });
  // Группа выбрана — в настройках больше делать нечего, показываем расписание.
  if (!stay) state.tab = "list";
  // Прежняя группа больше не текущая: её расписание на экране выдавало бы
  // себя за новое, если загрузка не удастся. Кэш чистим до запроса: если он
  // не дойдёт, на следующем запуске из кэша поднялась бы прежняя группа.
  state.data = null;
  state.lessons = new Map();
  dropCache();
  state.notes = {};
  notesTicket++;  // заметки прежней группы, если ещё в пути, уже не нужны
  writeNotes(state.notes);
  // «ведут у группы» в шторке преподавателя было про прежнюю группу
  state.teachers = null;
  dropGroupExams();
  // Группу выбирают, чтобы увидеть её расписание, — режим преподавателя
  // тут только мешал бы.
  if (state.teacher) resetTeacher();
  else loadExams();
  // Загрузку и ошибку с «Повторить» рисует render() по pending и failure.
  state.failure = "";
  state.pending = true;
  render();
  toTop();
  try {
    await loadSchedule(group.id);
    refreshNotes(group.id);
  } catch (err) {
    state.failure = explainFailure(err);
  } finally {
    state.pending = false;
  }
  if (!state.data) render();
}

/* ── каркас ──────────────────────────────────────────────────────── */

/* Иконки нижней панели — контуры из макета, цвет берут у кнопки. */
const TAB_ICONS = {
  list: '<path d="M4 6h1"></path><path d="M4 12h1"></path><path d="M4 18h1"></path>'
    + '<path d="M9 6h11"></path><path d="M9 12h11"></path><path d="M9 18h11"></path>',
  cal: '<rect x="3" y="5" width="18" height="16" rx="3"></rect><path d="M8 3v4"></path>'
    + '<path d="M16 3v4"></path><path d="M3 11h18"></path>',
  settings: '<path d="M5 20v-6"></path><path d="M5 10V4"></path><path d="M12 20v-9"></path>'
    + '<path d="M12 7V4"></path><path d="M19 20v-3"></path><path d="M19 13V4"></path>'
    + '<path d="M2 14h6"></path><path d="M9 7h6"></path><path d="M16 17h6"></path>',
};

function renderTabs() {
  const bar = $("tabbar");
  bar.replaceChildren();
  [["list", "Расписание"], ["cal", "Календарь"], ["settings", "Настройки"]].forEach(([key, label]) => {
    const btn = el("button", state.tab === key ? "on" : null);
    const icon = el("span", "icon");
    icon.innerHTML = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" '
      + `stroke-linecap="round" stroke-linejoin="round">${TAB_ICONS[key]}</svg>`;
    btn.append(icon, el("span", "label", label));
    btn.onclick = () => { haptic(); openTab(key); };
    bar.append(btn);
  });
}

function openTab(key) {
  state.tab = key;
  render();
  toTop();
  // Каталог сайта читается при первом заходе в настройки, а не на старте:
  // тому, у кого группа уже выбрана, эти запросы ни к чему.
  if (key === "settings" && !state.settings) {
    loadSettings()
      .then(() => render())
      .catch((err) => {
        // человек уже ушёл с настроек — ошибку поверх чужого экрана не рисуем
        if (state.tab === "settings") showError(explainFailure(err), () => openTab("settings"));
      });
  }
}

/* Список наверх — только после явного перехода: вкладка, группа, неделя,
   режим. Фоновые перерисовки (пришли заметки, настройки от бота, свежее
   расписание) оставляют его там, где его листали. */
function toTop() {
  if (!state.sheet) window.scrollTo({ top: 0 });
}

function render() {
  const data = state.data;
  // Вкладки рисуем всегда: даже когда расписания ещё нет, из приложения
  // нужно попасть в настройки и выбрать его.
  renderTopbar();
  renderTabs();

  if (state.tab === "settings") {
    renderSettings();
  } else if (examMode() && renderExams()) {
    // экран уже нарисован
  } else if (teacherMode() && !state.tdata) {
    // расписание преподавателя ещё идёт или не пришло; кнопка в шапке
    // при этом на месте — к своей группе можно вернуться в любой момент
    if (state.terror) {
      showError(state.terror, () => {
        state.terror = "";
        render();
        loadTeacher(state.teacher);
      });
    } else {
      $("view").replaceChildren(loadingBox("Собираем расписание преподавателя…"));
    }
  } else if (teacherMode()) {
    if (state.tab === "list") renderList();
    else renderCalendar();
  } else if (!data && state.failure) {
    showError(state.failure, () => loadGroup());
  } else if (!data && state.pending) {
    $("view").replaceChildren(loadingBox("Загружаем расписание…"));
  } else if (!data || data.empty) {
    const box = el("div", "state");
    box.append(el("b", null, "Расписание не выбрано"),
      el("div", null, data?.message || "Откройте «Настройки» и выберите факультет, курс и группу."));
    const go = el("button", "close-btn", "Открыть настройки");
    go.onclick = () => { haptic(); openTab("settings"); };
    box.append(go);
    $("view").replaceChildren(box);
  } else if (state.tab === "list") {
    renderList();
  } else {
    renderCalendar();
  }

  syncTopbarHeight();
  syncBackButton();
  // наверх render() не прокручивает — это делает toTop() при переходах
}

function loadingBox(text) {
  const box = el("div", "state");
  box.append(el("div", "spinner"), el("div", null, text), el("div", "retry-note"));
  return box;
}

function showError(message, retry) {
  const box = el("div", "state");
  box.append(el("b", null, "Не удалось загрузить"), el("div", null, message));
  if (retry) {
    const again = el("button", "close-btn", "Повторить");
    again.onclick = () => { haptic(); retry(); };
    box.append(again);
  }
  $("view").replaceChildren(box);
}

function iso(y, m, d) {
  return `${y}-${String(m).padStart(2, "0")}-${String(d).padStart(2, "0")}`;
}
/* Форма слова при числе: 1 пара, 2 пары, 5 пар, 21 пара, 112 пар. */
function plural(n, one, few, many) {
  const tens = n % 100;
  if (tens >= 11 && tens <= 14) return many;
  if (n % 10 === 1) return one;
  if (n % 10 >= 2 && n % 10 <= 4) return few;
  return many;
}
const pluralPairs = (n) => `${n} ${plural(n, "ПАРА", "ПАРЫ", "ПАР")}`;
function syncTopbarHeight() {
  const bar = document.getElementById("topbar");
  document.documentElement.style.setProperty("--topbar-h", `${bar.offsetHeight}px`);
}
function shortDate(value) {
  const [, m, d] = value.split("-");
  return `${d}.${m}`;
}

/* Высота видимой части окна по данным самого Telegram.

   100vh внутри мини-аппа больше того, что реально видно: сверху ещё шапка
   клиента, и на короткой странице нижняя панель оказывалась за краем экрана.
   viewportStableHeight — высота без учёта клавиатуры и анимаций, то есть
   именно та, под которую надо верстать. Значение приходит заново на каждое
   изменение окна: разворот мини-аппа, поворот телефона. */
function syncViewportHeight() {
  const height = tg?.viewportStableHeight;
  const app = document.querySelector(".app");
  if (!app || !height) return;
  app.style.minHeight = `${height}px`;
}

async function boot() {
  PICK_KEYS.forEach((key) => {
    const pick = readJson(key);
    if (validPick(pick)) state[key] = pick;
  });
  // Manrope приезжает позже первого кадра и шире системного шрифта —
  // заголовок подгоняется заново, когда шрифт загрузился.
  document.fonts?.addEventListener?.("loadingdone", () => {
    fitTitle();
    syncTopbarHeight();
  });
  if (tg) {
    tg.ready();
    tg.expand();
    tg.setHeaderColor?.("#f6f4f0");
    tg.setBackgroundColor?.("#f6f4f0");
    tg.BackButton?.onClick?.(goBack);
    tg.onEvent?.("viewportChanged", syncViewportHeight);
    // Возврат в свёрнутое приложение: Telegram шлёт activated (Bot API 8.0),
    // браузер — visibilitychange. Оба ведут в одну проверку с порогом.
    tg.onEvent?.("activated", resumed);
    syncViewportHeight();
  }
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "visible") resumed();
  });
  await loadInitial();
}

/* Приложение, открытое в фоне сутки, показывало вчерашнее «сегодня» и не
   знало о перезаливе файла. При возврате, если с прошлой сверки прошло
   заметное время или сменились сутки, сверяем расписание и заметки — тихо,
   как при запуске из кэша. */
let resumedAt = Date.now();

function resumed() {
  const now = Date.now();
  const sameDay = localIso(resumedAt) === localIso(now);
  if (now - resumedAt < CACHE_TRUST_MS && sameDay) return;
  resumedAt = now;
  if (!sameDay) {
    // Новый день: сессия могла начаться или кончиться, вчерашний выбор
    // «Пары | Экзамены» этому не помеха.
    state.mode = "";
    render();
  }
  revalidate();
}

function revalidate() {
  if (state.pending || state.busy) return;
  if (!state.data) {
    // На экране ошибка первой загрузки — пробуем ещё раз сами.
    if (state.failure) loadGroup();
    return;
  }
  const cached = readCache();
  loadSchedule("", cached?.etag || "")
    .catch((err) => {
      console.warn("расписание не сверилось:", err);
      warnIfExpired(err);
    });
  refreshNotes();
  loadExams();
  if (state.teacher) loadTeacher(state.teacher);
}

/* Пока идут повторные попытки, пишем об этом прямо в окно загрузки. */
document.addEventListener("api-retry", (event) => {
  const note = document.querySelector(".state .retry-note");
  if (note) {
    note.textContent =
      `Связь неустойчивая, попытка ${event.detail} из ${API_ATTEMPTS}…`;
  }
});

/* Заметки тянем всегда, даже когда расписание взято из кэша: их правят чаще
   расписания, в том числе с другого устройства, а весят они считанные байты.
   Без сети на экране остаются заметки из прошлого запуска — это не ошибка,
   её только пишем в консоль. А вот падение самой отрисовки глотать нельзя. */
function refreshNotes(groupId = "") {
  loadNotes(groupId)
    .then((fresh) => { if (fresh) render(); },
      (err) => console.warn("заметки не обновились:", err))
    .catch((err) => console.error("отрисовка после заметок упала:", err));
}

async function loadInitial() {
  dropLegacyKeys();
  state.notes = readNotes();
  // Открытый в прошлый раз преподаватель поднимается параллельно с группой:
  // группа нужна и ему — по её парам видно, к чему можно писать заметки.
  state.teacher = readTeacher();
  // Настройки сверяются с ботом параллельно со всем остальным: копия на
  // устройстве пропадает с каждой сменой адреса туннеля.
  syncPrefs();
  const exams = loadExams();
  if (state.teacher) {
    render();
    loadTeacher(state.teacher);
  }
  await loadGroup(exams);
}

/* Расписание своей группы: из кэша сразу, у сервера — условным запросом.
   Она же — «Повторить» на экране ошибки первой загрузки. */
async function loadGroup(exams = null) {
  state.failure = "";
  let cached = readCache();
  if (cached) {
    try {
      applyData(cached.data);
    } catch (err) {
      // Кэш прошёл проверку формы, но отрисовку всё равно уронил. Без этого
      // boot() умирал бы здесь, до запроса к серверу, — вечный спиннер.
      console.error("кэш расписания не подошёл:", err);
      dropCache();
      cached = null;
      state.data = null;
      state.lessons = new Map();
    }
  }
  if (cached) {
    refreshNotes();
    if (trusted(cached)) return;
    try {
      // Без group_id: группу называет сервер. Если её сменили с другого
      // устройства, метка не совпадёт и придёт уже новое расписание.
      await loadSchedule("", cached.etag);
    } catch (err) {
      // Связи нет — на экране расписание из кэша, заменить его нечем. Но
      // устаревшую сессию молча не прячем: иначе человек узнает о ней только
      // при первой правке заметки.
      warnIfExpired(err);
    }
    return;
  }

  // Кэша нет — первый запуск или новый адрес туннеля. Загрузку и ошибку
  // рисует render() по state.pending и state.failure. На экране
  // преподаватель — они не видны поверх него: группа тут нужна только для
  // заметок, а к ней он вернётся кнопкой в шапке и увидит, что с ней.
  state.pending = true;
  render();
  try {
    if (exams) {
      await Promise.race([exams,
        new Promise((done) => setTimeout(done, EXAMS_FIRST_WAIT_MS))]);
    }
    await loadSchedule();
    refreshNotes();
  } catch (err) {
    state.failure = explainFailure(err);
  } finally {
    state.pending = false;
  }
  if (!state.data) render();
}

/* Почему не загрузилось — человеческим языком. Сервер на запрос без подписи
   отвечает одинаково, а причины разные: не поднялся мост Telegram или
   страницу открыли в обычном браузере. */
function explainFailure(err) {
  if (!window.Telegram) {
    return "Не загрузился мост Telegram. Закройте приложение и откройте снова.";
  }
  if (!tg?.initData) {
    return "Приложение открыто вне Telegram. Откройте его кнопкой «Расписание» в боте.";
  }
  if (err?.status === 401 && err.reason === "expired") {
    // Подпись Telegram живёт ограниченное время, а окно приложения могли
    // держать открытым сутки. Повтор не поможет: новую подпись Telegram
    // выдаёт только при новом открытии.
    return "Сессия устарела. Закройте приложение и откройте его заново "
      + "кнопкой «Расписание» в чате с ботом.";
  }
  if (err?.timeout) {
    // Адрес быстрого туннеля меняется при каждом переподключении, и уже
    // открытое окно остаётся на прошлом поддомене: оттуда запросы никуда
    // не приходят. Кнопка в боте к этому времени уже ведёт на новый адрес.
    return "Сервер не отвечает. Скорее всего сменился адрес приложения — "
      + "закройте окно и откройте расписание заново кнопкой в боте.";
  }
  return String(err?.message || err);
}

/* Фоновая сверка глотает ошибки сети — на экране остаётся кэш. Устаревшую
   сессию так прятать нельзя: дальше не сохранится ни одна правка. */
function warnIfExpired(err) {
  if (err?.status === 401 && err.reason === "expired") showToast(explainFailure(err));
}

/* Последний рубеж: что-то упало мимо всех обработчиков — показываем
   ошибку с повтором вместо вечного «Загружаем…». Отметка для страховки в
   index.html: скрипт разобрался и дошёл до запуска, дальше ошибки — наши. */
window.__vstuBooted = true;
boot().catch((err) => {
  console.error("запуск не удался:", err);
  showError(explainFailure(err), () => location.reload());
});
