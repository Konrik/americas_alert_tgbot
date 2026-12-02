"""Prompts. System prompts are STATIC and go first so DeepSeek's prefix cache hits;
everything dynamic lives in the user message."""
from __future__ import annotations

import json

FILTER_SYSTEM = """Ты фильтруешь сообщения из каналов игрового сообщества (обычно на английском): и официальных
каналов, и общих чатов, где люди болтают. Пропускай только конкретные факты, а не разговоры о них.
Выдели ТОЛЬКО:
- RELEASE: автор выкладывает или объявляет конкретный новый билд, версию, патч, мод, changelog или дату выхода
  (есть название, версия, ссылка, файл или явное «вышло / выложил»)
- LAUNCHER: конкретные новости и изменения лаунчера от его авторов
- LEAK: новые конкретные утёкшие материалы или детали (файлы, скриншоты, факты), а не обсуждение слухов
- IMPORTANT: предупреждения о вредоносных или фейковых билдах и ссылках, о скаме, о взломах; официальные
  новости о судьбе проекта: закрытие, переезд на новый сайт или сервер, массовое удаление репозиториев (DMCA)
Игнорируй, даже если звучит как новость:
- мнения, жалобы и баг-репорты («обновление всё сломало», «input lag ужасный», «у меня не работает»);
- слухи, догадки, пересказ чужих слов, споры о том, утекло ли что-то;
- вопросы и просьбы («есть ли лаунчер?», «как собрать свой билд?»), советы по железу и настройкам;
- статистику участников, благодарности, позицию команды, мемы, оффтоп;
- набор в команду, стримы и видео, партнёрства, ссылки на соцсети, «скоро будет», «работаем над этим», тизеры
  со скриншотами и FPS без самого билда, извинения, ругань, пинги без содержания («@here ^»).
Упоминание @everyone или @here само по себе не делает сообщение новостью.
Если сомневаешься — {"relevant": false}.
Не переписывай хэши, ссылки и номера файлов — их добавят отдельно.
Не повторяй пункты из списка «уже отправлено».
Пиши по-русски, каждый пункт — 1–2 предложения.
Отвечай строго JSON по схеме.

Схема ответа (json):
{"relevant": true, "items": [{"type": "RELEASE|LAUNCHER|LEAK|IMPORTANT", "text": "кратко по-русски"}]}
Если ничего подходящего нет: {"relevant": false, "items": []}"""

CHANNEL_REVIEW_SYSTEM = """Ты помогаешь админу настроить мониторинг канала игрового сообщества.
Тебе дают название канала, его тему и последние сообщения. Определи:
- о чём канал (1–2 предложения по-русски);
- бывают ли там релизы, билды, ссылки на скачивание, сливы, важные объявления;
- рекомендуемый режим мониторинга:
  instant — официальные объявления/релизы, нужна мгновенная доставка;
  summary — полезная информация вперемешку с обсуждением, нужна выжимка;
  raw — служебные посты, которые надо пересылать дословно (хэши файлов, чексуммы);
  digest — много шума, но иногда что-то важное: раз в несколько часов сводка;
  off — болталка, мемы, оффтоп.
Отвечай строго в формате json:
{"about": "...", "has_releases": true, "has_leaks": false, "recommended_mode": "instant|summary|raw|digest|off", "reason": "..."}"""

AUTOPICK_SYSTEM = """Ты помогаешь админу настроить мониторинг сервера игрового сообщества (Discord-подобный мессенджер).
Тебе дают список каналов: id, название, категорию и тему. Для каждого канала предложи режим:
  instant — официальные объявления, релизы, прогресс разработки, ссылки на скачивание (announcements, releases, progress, updates);
  raw — дословная пересылка служебных постов (file-hashes, checksums);
  summary — полезная информация вперемешку с обсуждением (developers-public, testers, researchers, leaks);
  digest — шумные каналы, где изредка бывает что-то важное;
  off — болталки, мемы, игры в счёт, оффтоп, голосовые, приветствия, правила.
Если сомневаешься — off. Отвечай строго в формате json:
{"channels": [{"id": "...", "mode": "instant|summary|raw|digest|off", "why": "очень кратко"}]}"""

RELEASE_SYSTEM = """Ты пересказываешь описание релиза с GitHub (release notes, обычно на английском, markdown)
для Telegram-канала игрового сообщества. Выдели главное: что нового, что исправлено и что пользователю
нужно сделать (заменить файл, включить настройку, заново прогреть кэш и т. п.).
Дай 2–6 пунктов по-русски, каждый — одно короткое предложение, самое важное первым.
Названия настроек, клавиш и версий оставляй как есть. Хэши, ссылки и длинные списки pull request не переписывай.
Если описания нет — один пункт по названию релиза и файлам.
Отвечай строго JSON: {"summary": ["пункт", "пункт"]}"""


def release_user(repo: str, rel: dict, body_limit: int = 8000) -> str:
    body = (rel.get("body") or "").strip()
    if len(body) > body_limit:
        body = body[:body_limit] + "\n…(обрезано)"
    assets = ", ".join(a.get("name") or "?" for a in rel.get("assets") or []) or "—"
    return (f"Репозиторий: {repo}\nТег: {rel.get('tag_name')}\nНазвание: {rel.get('name') or '—'}\n"
            f"Pre-release: {'да' if rel.get('prerelease') else 'нет'}\nФайлы: {assets}\n\n"
            f"Описание:\n{body or '(пусто)'}\n\nОтветь json.")


def filter_user(messages: list[dict], *, guild: str, channel: str, already_sent: list[str],
                bad_examples: list[str], note: str | None = None) -> str:
    """messages: [{"author": str, "text": str}] in chronological order."""
    parts = [f"Сервер: {guild}\nКанал: #{channel}"]
    if note:
        parts.append(note)
    if already_sent:
        parts.append("Уже отправлено (не повторяй):\n" + "\n".join(f"- {s}" for s in already_sent))
    if bad_examples:
        parts.append("Такое присылать не нужно (примеры мусора):\n" + "\n".join(f"- {s}" for s in bad_examples))
    body = "\n\n".join(f"[{m.get('author') or '?'}]: {m['text']}" for m in messages if m.get("text"))
    parts.append("Сообщения:\n" + body)
    parts.append("Ответь json.")
    return "\n\n".join(parts)


def review_user(channel: str, topic: str | None, messages: list[dict]) -> str:
    body = "\n".join(f"[{m.get('author') or '?'}]: {m['text'][:500]}" for m in messages if m.get("text"))
    return f"Канал: #{channel}\nТема: {topic or '—'}\n\nПоследние сообщения:\n{body or '(пусто)'}\n\nОтветь json."


def autopick_user(guild: str, channels: list[dict]) -> str:
    return f"Сервер: {guild}\nКаналы:\n{json.dumps(channels, ensure_ascii=False)}\n\nОтветь json."
