"""Who lives with Kuro: PIN logins, per-person inboxes and scheduled reminders, stored as JSON under data/."""
import hashlib
import hmac
import json
import os
import re
import secrets
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path

DATA = Path(os.getenv('KURO_DATA', Path(__file__).with_name('data')))
SESSION_DAYS = 30
MAX_TRIES, LOCK_S = 5, 300
MAX_MESSAGES = 500
COOKIE = 'kuro_session'
failures = {}  # user id -> (count, locked_until)


def _load(name, default):
    try:
        return json.loads((DATA / name).read_text())
    except (OSError, ValueError):
        return default


def _save(name, value):
    DATA.mkdir(parents=True, exist_ok=True)
    tmp = DATA / (name + '.tmp')
    tmp.write_text(json.dumps(value, indent=1))
    tmp.replace(DATA / name)  # atomic: a crash never leaves half a file


def _secret():
    path = DATA / 'secret'
    try:
        return path.read_bytes()
    except OSError:
        DATA.mkdir(parents=True, exist_ok=True)
        path.write_bytes(secrets.token_bytes(32))
        path.chmod(0o600)
        return path.read_bytes()


# --- People -------------------------------------------------------------------
def hash_pin(pin, salt=None):
    salt = salt or secrets.token_hex(8)
    return f'{salt}${hashlib.pbkdf2_hmac("sha256", pin.encode(), salt.encode(), 200_000).hex()}'


def valid_pin(pin):
    return isinstance(pin, str) and re.fullmatch(r'\d{4}', pin) is not None


def users():
    return _load('users.json', [])


def public(user):
    return {k: user.get(k) for k in ('id', 'name', 'aliases', 'admin', 'room', 'face_name')}


def get(user_id):
    return next((u for u in users() if u['id'] == user_id), None)


def resolve(name):
    """A name or alias ('mum', 'Mom', 'mother') -> user, case- and space-insensitive."""
    key = re.sub(r'\s+', ' ', str(name or '')).strip().lower()
    return next((u for u in users() if key and key in [u['name'].lower(), *(a.lower() for a in u.get('aliases', []))]), None)


def clean_fields(body, creating):
    """Validate admin/user edits. Raises ValueError with a message for the page."""
    out = {}
    if 'name' in body or creating:
        name = str(body.get('name', '')).strip()[:40]
        if not name:
            raise ValueError('Enter a name.')
        out['name'] = name
    if 'pin' in body or creating:
        if not valid_pin(body.get('pin')):
            raise ValueError('The PIN must be 4 digits.')
        out['pin'] = hash_pin(body['pin'])
    if 'aliases' in body:
        raw = body['aliases'] if isinstance(body['aliases'], list) else str(body['aliases']).split(',')
        out['aliases'] = [a.strip()[:30] for a in raw if str(a).strip()][:10]
    for key in ('room', 'face_name'):
        if key in body:
            out[key] = str(body[key] or '').strip()[:60]
    if 'admin' in body:
        out['admin'] = bool(body['admin'])
    return out


def add_user(body, admin=False):
    fields = clean_fields(body, creating=True)
    everyone = users()
    if resolve(fields['name']):  # clashes with someone's name or alias
        raise ValueError(f'{fields["name"]} already exists.')
    user = {'id': uuid.uuid4().hex[:12], 'aliases': [], 'room': '', 'face_name': fields['name'], 'admin': admin, **fields}
    _save('users.json', everyone + [user])
    return user


def update_user(user_id, body):
    everyone = users()
    user = next((u for u in everyone if u['id'] == user_id), None)
    if not user:
        raise KeyError(user_id)
    fields = clean_fields(body, creating=False)
    if 'name' in fields and any(u['id'] != user_id and u['name'].lower() == fields['name'].lower() for u in everyone):
        raise ValueError(f'{fields["name"]} already exists.')
    user.update(fields)
    if not any(u.get('admin') for u in everyone):
        raise ValueError('Keep at least one admin.')
    _save('users.json', everyone)
    return user


def delete_user(user_id):
    everyone = [u for u in users() if u['id'] != user_id]
    if not any(u.get('admin') for u in everyone) and everyone:
        raise ValueError('Keep at least one admin.')
    _save('users.json', everyone)


def check_pin(user_id, pin, now=None):
    """Returns (user, error). Five wrong PINs lock that person for five minutes."""
    now = now or time.time()
    count, until = failures.get(user_id, (0, 0))
    if until > now:
        return None, f'Too many wrong PINs. Try again in {int((until - now) // 60) + 1} min.'
    user = get(user_id)
    if user and isinstance(pin, str):
        salt = user['pin'].split('$')[0]
        if hmac.compare_digest(hash_pin(pin, salt), user['pin']):
            failures.pop(user_id, None)
            return user, None
    count += 1
    failures[user_id] = (0, now + LOCK_S) if count >= MAX_TRIES else (count, 0)
    return None, 'Wrong PIN.' if count < MAX_TRIES else 'Too many wrong PINs. Try again in 5 min.'


def setup_code():
    """A one-time code for creating the first admin, shown only on the server's console and in data/setup-code,
    so a public address can't be claimed by whoever finds it first."""
    path = DATA / 'setup-code'
    try:
        return path.read_text().strip()
    except OSError:
        DATA.mkdir(parents=True, exist_ok=True)
        path.write_text(f'{secrets.randbelow(10**6):06d}')
        path.chmod(0o600)
        return path.read_text().strip()


# --- Sessions: user.expiry.signature, nothing stored server-side ----------------
def make_session(user_id, now=None):
    expiry = int((now or time.time()) + SESSION_DAYS * 86400)
    body = f'{user_id}.{expiry}'
    return body + '.' + hmac.new(_secret(), body.encode(), 'sha256').hexdigest()


def read_session(token, now=None):
    try:
        user_id, expiry, signature = str(token).split('.')
        good = hmac.new(_secret(), f'{user_id}.{expiry}'.encode(), 'sha256').hexdigest()
        if hmac.compare_digest(good, signature) and int(expiry) > (now or time.time()):
            return get(user_id)
    except ValueError:
        pass
    return None


# --- Inbox ------------------------------------------------------------------------
def add_message(text, to='*', from_name='Kuro', reply_to=None, error=False):
    message = {'id': uuid.uuid4().hex, 'to': to, 'from_name': from_name, 'text': text, 'reply_to': reply_to,
               'error': error, 'time': datetime.now().isoformat(timespec='seconds'), 'read_by': []}
    if not reply_to:  # replies to message_person show in their task step, not the inbox
        _save('messages.json', (_load('messages.json', []) + [message])[-MAX_MESSAGES:])
    return message


def for_user(message, user_id):
    return message['to'] in ('*', user_id)


def inbox(user_id, unread=False):
    return [m for m in _load('messages.json', []) if for_user(m, user_id) and not (unread and user_id in m['read_by'])]


def mark_read(user_id, ids):
    messages = _load('messages.json', [])
    for m in messages:
        if m['id'] in ids and for_user(m, user_id) and user_id not in m['read_by']:
            m['read_by'].append(user_id)
    _save('messages.json', messages)


# --- Reminders --------------------------------------------------------------------
def reminders():
    return _load('reminders.json', [])


def add_reminder(owner, request, plan, at, daily):
    when = datetime.fromisoformat(at)  # local time 'YYYY-MM-DDTHH:MM'
    if not daily and when < datetime.now() - timedelta(seconds=30):
        raise ValueError(f'{at} has already passed.')
    reminder = {'id': uuid.uuid4().hex[:12], 'owner': owner, 'request': request, 'plan': plan,
                'at': when.isoformat(timespec='seconds'), 'daily': bool(daily)}
    _save('reminders.json', reminders() + [reminder])
    return reminder


def remove_reminder(reminder_id):
    _save('reminders.json', [r for r in reminders() if r['id'] != reminder_id])


def due(now=None):
    now = now or datetime.now()
    return [r for r in reminders() if datetime.fromisoformat(r['at']) <= now]


def finish(reminder, now=None):
    """After a run (or a miss): daily reminders move to their next time, others are removed."""
    now = now or datetime.now()
    rest = [r for r in reminders() if r['id'] != reminder['id']]
    if reminder['daily']:
        nxt = datetime.fromisoformat(reminder['at'])
        while nxt <= now:
            nxt += timedelta(days=1)
        rest.append({**reminder, 'at': nxt.isoformat(timespec='seconds')})
    _save('reminders.json', rest)
