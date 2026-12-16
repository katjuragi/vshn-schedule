"""Produce the small public feed used by the Telegram notification worker."""
from collections import defaultdict
from datetime import date, datetime, timedelta
from hashlib import sha256
from html import escape
import json
from pathlib import Path

PROJECTION = ('date', 'start_time', 'end_time', 'discipline', 'room', 'address', 'lesson_type', 'teacher')
RETENTION = 6 * 3600
WEEKDAYS = ('Понедельник', 'Вторник', 'Среда', 'Четверг', 'Пятница', 'Суббота', 'Воскресенье')
LESSON_SLOTS = json.loads(Path(__file__).with_name('lesson-slots.json').read_text(encoding='utf-8'))


def notice_rows(entry, today):
    return {tuple(item.get(key, '') for key in PROJECTION) for item in entry['items']
            if item.get('date', '') >= today}


def changes_for_group(old, new, group, today):
    removed, added = set(), set()
    for week, groups in new['weeks'].items():
        before = old['weeks'].get(week, {}).get(group)
        after = groups.get(group)
        if not before or not after or after.get('stale'):
            continue
        previous, current = notice_rows(before, today), notice_rows(after, today)
        removed.update(previous - current)
        added.update(current - previous)
    return sorted(removed), sorted(added)


def lesson_card(item, start):
    slot = start.strftime('%H:%M') if start else 'Время не указано'
    if start and (end := parse_start(item.get('end_time', ''))):
        slot += '–' + end.strftime('%H:%M')
    title = item.get('discipline') or 'Занятие'
    details = [item.get('lesson_type'), item.get('teacher')]
    if item.get('room'):
        details.append('Аудитория: ' + item['room'])
    details.append(item.get('note'))
    return slot, title, '\n'.join(filter(None, details))


def truncate(text, limit):
    encoded = text.encode('utf-16-le')
    if len(encoded) <= limit * 2:
        return text
    return encoded[:(limit - 1) * 2].decode('utf-16-le', 'ignore') + '…'


def lesson_blocks(cards, surrounding_text):
    budget = (4096 - len(surrounding_text.encode('utf-16-le')) // 2) // len(cards)
    blocks = []
    for slot, title, details in cards:
        available = budget - len(slot.encode('utf-16-le')) // 2 - 4
        title = truncate(title, max(1, available))
        lines = [f'<b>{escape(slot, quote=False)}</b>', f'<b>{escape(title, quote=False)}</b>']
        remaining = available - len(title.encode('utf-16-le')) // 2
        if details and remaining > 0:
            lines.append(escape(truncate(details, remaining), quote=False))
        blocks.append('<blockquote>' + '\n'.join(lines) + '</blockquote>')
    return '\n\n'.join(blocks)


def morning_message(group, day, cards, greeting):
    september = date(day.year - (day.month < 9), 9, 1)
    first_monday = september - timedelta(days=september.weekday())
    week = (day - first_monday).days // 7 + 1
    heading = f'{WEEKDAYS[day.weekday()]} {day:%d.%m.%Y}'
    plain_header = f'🛢️ Учебная неделя №{week}\n{greeting}\n\n{heading}\n{group}\n\n'
    header = f'🛢️ Учебная неделя №{week}\n{greeting}\n\n<b>{heading}</b>\n{escape(group, quote=False)}\n\n'
    return header + lesson_blocks(cards, plain_header)


def change_message(group, removed, added):
    changes = [(row, '➖ Убрали') for row in removed]
    changes.extend((row, '➕ Добавили') for row in added)
    changes.sort(key=lambda change: change[0][:2])
    cards = []
    for row, label in changes[:8]:
        item = dict(zip(PROJECTION, row))
        day = date.fromisoformat(item['date'])
        slot, title, details = lesson_card(item, parse_start(item['start_time']))
        details = '\n'.join(filter(None, (details, item['address'])))
        cards.append((f'{label} · {day:%d.%m.%Y}\n{slot}', title, details))
    heading = '🛢️ Изменилось расписание'
    group_line = f'Группа {group}\n\n'
    footer = f'\n\nЕщё изменений: {len(changes) - 8}' if len(changes) > 8 else ''
    return (
        f'<b>{heading}</b>\n{escape(group_line, quote=False)}'
        + lesson_blocks(cards, f'{heading}\n{group_line}{footer}')
        + footer
    )


def next_first_lessons(data, now):
    today = now.date()
    options = {}
    for offset in (0, 1):
        day = today + timedelta(days=offset)
        weekday = (day - timedelta(days=day.weekday())).isoformat()
        iso = day.isoformat()
        for group, entry in data['weeks'].get(weekday, {}).items():
            if group not in data['groups']:
                continue
            lessons = [item for item in entry['items'] if item.get('date') == iso]
            timed = [(start, item) for item in lessons
                     if (start := parse_start(item.get('start_time', '')))]
            if not timed:
                continue
            first = min(start for start, _ in timed)
            at = int(datetime.combine(day, first, tzinfo=now.tzinfo).timestamp())
            first_cards = sorted({lesson_card(item, start) for start, item in timed if start == first})
            all_cards = sorted({lesson_card(item, start) for start, item in timed})
            intervals = [(start, parse_start(item.get('end_time', ''))) for start, item in timed]
            windows = []
            if len(timed) == len(lessons) and all(end and start < end for start, end in intervals):
                last_start = max(start for start, _ in intervals)
                for number, (from_time, to_time) in enumerate(LESSON_SLOTS, start=1):
                    start, end = parse_start(from_time), parse_start(to_time)
                    if end <= last_start and not any(a < end and b > start for a, b in intervals):
                        windows.append((f'{from_time}–{to_time}', 'Окно', f'{number} пара'))
            before_first = [card for card in windows if card[0][:5] < first.strftime('%H:%M')]
            greeting = f'Доброе утро! Первая пара сегодня в {first:%H:%M}'
            text = morning_message(group, day, before_first + first_cards, greeting)
            full = morning_message(group, day, sorted(all_cards + windows), 'Доброе утро!')
            options.setdefault(iso, {})[group] = [at, text, full]
    return options


def parse_start(value):
    try:
        return datetime.strptime(value, '%H:%M').time()
    except (TypeError, ValueError):
        return None


def create_feed(old, new, prior, now, initial=False):
    epoch = int(now.timestamp())
    events = defaultdict(list)
    active_groups = set(new['groups'])
    for group, rows in prior.get('changes', {}).items():
        recent = [row for row in rows if row[1] > epoch - RETENTION]
        if group in active_groups and recent:
            events[group].extend(recent)
    if not initial:
        for group in new['groups']:
            removed, added = changes_for_group(old, new, group, now.date().isoformat())
            if not removed and not added:
                continue
            payload = json.dumps([epoch, removed, added], ensure_ascii=False).encode()
            identifier = sha256(payload).hexdigest()[:24]
            events[group].append([identifier, epoch, change_message(group, removed, added)])
    return {'groups': new['groups'], 'first': next_first_lessons(new, now), 'changes': dict(events)}


def write_feed(path: Path, old, new, prior, now, initial=False):
    feed = create_feed(old, new, prior, now, initial)
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps(feed, ensure_ascii=False, separators=(',', ':')) + '\n', encoding='utf-8')
    temporary.replace(path)
