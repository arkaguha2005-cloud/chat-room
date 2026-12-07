import hashlib
import os
from collections import defaultdict

from django.core.cache import cache
from django.db.models import Max

from chat.models import ChatUser

MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024  # 10 MB
MAX_AVATAR_BYTES = 3 * 1024 * 1024  # 3 MB
IMAGE_EXTS = {'.png', '.jpg', '.jpeg', '.gif', '.webp'}
AUDIO_EXTS = {'.webm', '.ogg', '.mp3', '.wav', '.m4a'}


def get_client_ip(request):
    forwarded = request.META.get('HTTP_X_FORWARDED_FOR')
    if forwarded:
        return forwarded.split(',')[0].strip()
    return request.META.get('REMOTE_ADDR', 'unknown')


def make_rl_key(prefix, *parts):
    raw = ':'.join(str(p) for p in parts)
    digest = hashlib.sha256(raw.encode('utf-8')).hexdigest()[:24]
    return f'rl:{prefix}:{digest}'


def is_rate_limited(bucket_key, limit, window_seconds):
    """Increment a cache counter and return True if the limit is exceeded."""
    try:
        count = cache.get(bucket_key, 0) + 1
        cache.set(bucket_key, count, timeout=window_seconds)
        return count > limit
    except Exception:
        return False


def dm_group_name(room_id, username):
    digest = hashlib.sha256((username or '').encode('utf-8')).hexdigest()[:24]
    return f'chat_dm_{room_id}_{digest}'


def classify_attachment(uploaded_file):
    """Validate file size and return (attachment_type, error_message)."""
    if uploaded_file.size > MAX_ATTACHMENT_BYTES:
        return '', 'Attachment exceeds the 10 MB limit.'
    ext = os.path.splitext(uploaded_file.name or '')[1].lower()
    ctype = (getattr(uploaded_file, 'content_type', '') or '').lower()
    if ctype.startswith('image/') or ext in IMAGE_EXTS:
        return 'image', ''
    if ctype.startswith('audio/') or ext in AUDIO_EXTS:
        return 'audio', ''
    return 'file', ''


def validate_avatar(uploaded_file):
    if uploaded_file.size > MAX_AVATAR_BYTES:
        return 'Avatar exceeds the 3 MB limit.'
    ext = os.path.splitext(uploaded_file.name or '')[1].lower()
    ctype = (getattr(uploaded_file, 'content_type', '') or '').lower()
    if not (ctype.startswith('image/') or ext in IMAGE_EXTS):
        return 'Avatar must be an image file (PNG, JPG, GIF, or WebP).'
    return ''


def get_room_read_watermark(room_id, exclude_username=''):
    """Return highest message ID read by any other user in the room."""
    qs = ChatUser.objects.filter(room_id=room_id, is_banned=False)
    if exclude_username:
        qs = qs.exclude(username=exclude_username)
    agg = qs.aggregate(max_id=Max('last_read_message_id'))
    return agg['max_id'] or 0


def build_avatar_map(room_id):
    users = ChatUser.objects.filter(room_id=room_id).only('username', 'avatar')
    return {
        u.username: (u.avatar.url if u.avatar else '')
        for u in users
    }


def serialize_message(msg, avatar_map=None, max_other_read_id=0):
    """Return a JSON-serializable dictionary representation of a Message."""
    grouped = defaultdict(list)
    for r in msg.reactions.all():
        grouped[r.emoji].append(r.user)

    reactions = [
        {'emoji': emoji, 'count': len(users), 'users': users}
        for emoji, users in grouped.items()
    ]

    reply_data = None
    if msg.reply_to_id and msg.reply_to:
        reply_data = {
            'id': msg.reply_to.id,
            'user': msg.reply_to.user,
            'value': (msg.reply_to.value or msg.reply_to.attachment_name or '[attachment]')[:120],
        }

    attachment_data = None
    if msg.attachment:
        attachment_data = {
            'url': msg.attachment.url,
            'name': msg.attachment_name or os.path.basename(msg.attachment.name),
            'type': msg.attachment_type or 'file',
        }

    return {
        'id': msg.id,
        'value': msg.value,
        'date': msg.date.isoformat(),
        'edited_at': msg.edited_at.isoformat() if msg.edited_at else None,
        'is_pinned': msg.is_pinned,
        'user': msg.user,
        'user_avatar': (avatar_map or {}).get(msg.user, ''),
        'room_id': msg.room_id,
        'reply_to': reply_data,
        'attachment': attachment_data,
        'reactions': reactions,
        'is_read': bool(max_other_read_id and msg.id <= max_other_read_id),
    }


def serialize_dm(dm, avatar_map=None):
    attachment_data = None
    if dm.attachment:
        attachment_data = {
            'url': dm.attachment.url,
            'name': dm.attachment_name or os.path.basename(dm.attachment.name),
            'type': dm.attachment_type or 'file',
        }
    return {
        'id': dm.id,
        'room_id': dm.room_id,
        'sender': dm.sender,
        'recipient': dm.recipient,
        'sender_avatar': (avatar_map or {}).get(dm.sender, ''),
        'value': dm.value,
        'attachment': attachment_data,
        'date': dm.date.isoformat(),
        'is_read': dm.is_read,
    }
