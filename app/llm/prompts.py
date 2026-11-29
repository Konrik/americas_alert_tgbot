"""Prompts. System prompts are STATIC and go first so DeepSeek's prefix cache hits;
everything dynamic lives in the user message."""
from __future__ import annotations

import json

FILTER_SYSTEM = """Ты фильтруешь сообщения из официальных каналов игрового сообщества (обычно на английском).
Выдели ТОЛЬКО:
- RELEASE: новый билд, версия, патч, changelog, дата выхода
- LAUNCHER: новости и изменения лаунчера
- LEAK: новая утёкшая информация
- IMPORTANT: предупреждения о безопасности, фейковых билдах и ссылках
Игнорируй: статистику участников, благодарности, споры, позицию команды, мемы, вопросы.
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
