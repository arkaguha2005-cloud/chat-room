from urllib.parse import quote, urlencode

from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from django.contrib.auth.hashers import check_password, make_password
from django.core.cache import cache
from django.db.models import Q
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from chat.models import ChatUser, DirectMessage, Message, MessageReaction, Room
from chat.utils import (
    build_avatar_map,
    classify_attachment,
    dm_group_name,
    get_client_ip,
    get_room_read_watermark,
    is_rate_limited,
    make_rl_key,
    serialize_dm,
    serialize_message,
    validate_avatar,
)


def _render_home_error(request, error, room='', username='', auth_mode='auto'):
    return render(request, 'home.html', {
        'error': error,
        'rooms': Room.objects.all().order_by('name'),
        'room_name': room,
        'username': username,
        'auth_mode': auth_mode,
    })


def _broadcast_group(group_name, payload):
    channel_layer = get_channel_layer()
    if channel_layer is not None:
        async_to_sync(channel_layer.group_send)(group_name, payload)


def _broadcast_room_event(room_id, payload):
    _broadcast_group(f'chat_room_{room_id}', payload)


def _get_authorized_member(request, room_obj):
    authorized = request.session.get('authorized_rooms', {})
    session_username = authorized.get(str(room_obj.id))
    if not session_username:
        return None, None
    chat_user = ChatUser.objects.filter(username=session_username, room=room_obj).first()
    if chat_user and chat_user.is_banned:
        authorized.pop(str(room_obj.id), None)
        request.session['authorized_rooms'] = authorized
        request.session.modified = True
        return None, chat_user
    return session_username, chat_user


# Create your views here.
@require_GET
def home(request):
    rooms = Room.objects.all().order_by('name')
    room_name = request.GET.get('room', '').strip()
    error = request.GET.get('error', '').strip()
    return render(request, 'home.html', {
        'rooms': rooms,
        'room_name': room_name,
        'error': error,
        'auth_mode': 'auto',
    })


@require_GET
def room(request, room):
    room_details = get_object_or_404(Room, name=room)
    session_username, chat_user = _get_authorized_member(request, room_details)
    if not session_username:
        params = {'room': room}
        if chat_user and chat_user.is_banned:
            params['error'] = 'You have been banned from this room.'
        return redirect(f'/?{urlencode(params)}')

    if chat_user:
        chat_user.last_seen = timezone.now()
        chat_user.save(update_fields=['last_seen'])

    authorized = request.session.get('authorized_rooms', {})
    rooms_data = []
    for r in Room.objects.all().order_by('name'):
        is_unlocked = str(r.id) in authorized
        last_msg = r.messages.order_by('-date', '-id').first() if is_unlocked else None
        rooms_data.append({
            'id': r.id,
            'name': r.name,
            'is_unlocked': is_unlocked,
            'msg_count': r.messages.count() if is_unlocked else 0,
            'last_message': last_msg,
        })

    unread_dm_rows = (
        DirectMessage.objects.filter(room=room_details, recipient=session_username, is_read=False)
        .values_list('sender', flat=True)
    )
    unread_dm_counts = {}
    for sender in unread_dm_rows:
        unread_dm_counts[sender] = unread_dm_counts.get(sender, 0) + 1

    members_data = []
    for member in ChatUser.objects.filter(room=room_details).order_by('username'):
        members_data.append({
            'username': member.username,
            'bio': member.bio,
            'avatar_url': member.avatar.url if member.avatar else '',
            'last_seen': member.last_seen.isoformat() if member.last_seen else '',
            'is_muted': member.is_muted,
            'is_banned': member.is_banned,
            'unread_dm_count': unread_dm_counts.get(member.username, 0),
        })

    avatar_map = build_avatar_map(room_details.id)
    pinned_qs = (
        Message.objects.filter(room=room_details, is_pinned=True)
        .select_related('reply_to')
        .prefetch_related('reactions')
    )
    pinned_messages = [serialize_message(m, avatar_map=avatar_map) for m in pinned_qs]

    return render(request, 'room.html', {
        'username': session_username,
        'room': room,
        'room_details': room_details,
        'rooms': rooms_data,
        'current_user_obj': chat_user,
        'is_room_creator': bool(room_details.creator and room_details.creator == session_username),
        'members_data': members_data,
        'pinned_messages': pinned_messages,
    })


@require_POST
def checkview(request):
    room_name = request.POST.get('room_name', '').strip()
    room_password = request.POST.get('room_password', '')
    username = request.POST.get('username', '').strip()
    user_password = request.POST.get('user_password', '')
    auth_mode = request.POST.get('auth_mode', 'auto').strip().lower()
    if auth_mode not in ('auto', 'login', 'register'):
        auth_mode = 'auto'

    if not room_name or not room_password or not username or not user_password:
        return _render_home_error(
            request,
            'Please enter room name, room password, username, and user password.',
            room_name,
            username,
            auth_mode,
        )

    rl_key = make_rl_key('login', get_client_ip(request), room_name)
    if cache.get(rl_key, 0) >= 10:
        return _render_home_error(
            request,
            'Too many failed login attempts. Please wait a few minutes before trying again.',
            room_name,
            username,
            auth_mode,
        )

    room_obj = Room.objects.filter(name=room_name).first()
    chat_user = ChatUser.objects.filter(username=username).select_related('room').first()

    if auth_mode == 'login':
        if not room_obj:
            return _render_home_error(
                request,
                f'Room "{room_name}" does not exist. Switch to Create / Register to create it.',
                room_name,
                username,
                auth_mode,
            )
        if not chat_user:
            return _render_home_error(
                request,
                f'Account "{username}" does not exist. Switch to Create / Register to sign up.',
                room_name,
                username,
                auth_mode,
            )
    elif auth_mode == 'register':
        if room_obj and not check_password(room_password, room_obj.password):
            is_rate_limited(rl_key, 10, 300)
            return _render_home_error(request, 'Incorrect room password.', room_name, username, auth_mode)
        if chat_user:
            return _render_home_error(
                request,
                f'Username "{username}" is already registered. Switch to Login / Join instead.',
                room_name,
                username,
                auth_mode,
            )

    if room_obj and room_obj.password and not check_password(room_password, room_obj.password):
        is_rate_limited(rl_key, 10, 300)
        return _render_home_error(request, 'Incorrect room password.', room_name, username, auth_mode)

    if chat_user:
        if not room_obj or chat_user.room_id != room_obj.id:
            return _render_home_error(
                request,
                f'User "{username}" is only allowed to log in to room "{chat_user.room.name}".',
                room_name,
                username,
                auth_mode,
            )
        if chat_user.is_banned:
            return _render_home_error(
                request,
                f'User "{username}" has been banned from "{room_obj.name}".',
                room_name,
                username,
                auth_mode,
            )
        if not check_password(user_password, chat_user.password):
            is_rate_limited(rl_key, 10, 300)
            return _render_home_error(request, 'Incorrect user password.', room_name, username, auth_mode)

    cache.delete(rl_key)

    if not room_obj:
        room_obj = Room.objects.create(
            name=room_name,
            password=make_password(room_password),
            creator=username,
        )
    elif not room_obj.password:
        room_obj.password = make_password(room_password)
        room_obj.save(update_fields=['password'])

    if not chat_user:
        ChatUser.objects.create(
            username=username,
            password=make_password(user_password),
            room=room_obj,
            last_seen=timezone.now(),
        )
    else:
        chat_user.last_seen = timezone.now()
        chat_user.save(update_fields=['last_seen'])

    authorized = request.session.get('authorized_rooms', {})
    authorized[str(room_obj.id)] = username
    request.session['authorized_rooms'] = authorized
    request.session.modified = True

    return redirect(f'/{quote(room_name, safe="")}/?{urlencode({"username": username})}')


@require_POST
def leave_room(request, room):
    room_details = Room.objects.filter(name=room).first()
    if room_details:
        authorized = request.session.get('authorized_rooms', {})
        if str(room_details.id) in authorized:
            authorized.pop(str(room_details.id), None)
            request.session['authorized_rooms'] = authorized
            request.session.modified = True
    return redirect('home')


@require_POST
def send(request):
    message = request.POST.get('message', '').strip()
    username = request.POST.get('username', '').strip()
    room_id = request.POST.get('room_id', '').strip()
    reply_to_id = request.POST.get('reply_to_id', '').strip()
    uploaded = request.FILES.get('attachment')

    if not username or not room_id or not room_id.isdigit() or (not message and not uploaded):
        return JsonResponse({'error': 'Message or attachment, username, and room are required.'}, status=400)

    room_obj = get_object_or_404(Room, id=int(room_id))
    authorized = request.session.get('authorized_rooms', {})
    if authorized.get(str(room_obj.id)) != username:
        return JsonResponse({'error': 'Unauthorized for this room.'}, status=403)

    chat_user = ChatUser.objects.filter(username=username, room=room_obj).first()
    if chat_user:
        if chat_user.is_banned:
            return JsonResponse({'error': 'You are banned from this room.'}, status=403)
        if chat_user.is_muted:
            return JsonResponse({'error': 'You are muted in this room.'}, status=403)

    if is_rate_limited(make_rl_key('msg', room_obj.id, username), 20, 10):
        return JsonResponse({'error': 'You are sending messages too fast. Please slow down.'}, status=429)

    reply_to = None
    if reply_to_id and reply_to_id.isdigit():
        reply_to = Message.objects.filter(id=int(reply_to_id), room=room_obj).first()

    attachment_type = ''
    attachment_name = ''
    if uploaded:
        attachment_type, err = classify_attachment(uploaded)
        if err:
            return JsonResponse({'error': err}, status=400)
        attachment_name = uploaded.name[:255]

    msg = Message.objects.create(
        value=message,
        user=username,
        room=room_obj,
        reply_to=reply_to,
        attachment=uploaded if uploaded else None,
        attachment_name=attachment_name,
        attachment_type=attachment_type,
    )
    if chat_user:
        chat_user.last_seen = timezone.now()
        chat_user.last_read_message_id = max(chat_user.last_read_message_id, msg.id)
        chat_user.save(update_fields=['last_seen', 'last_read_message_id'])

    msg_data = serialize_message(
        msg,
        avatar_map=build_avatar_map(room_obj.id),
        max_other_read_id=get_room_read_watermark(room_obj.id, exclude_username=username),
    )
    _broadcast_room_event(room_obj.id, {'type': 'chat_message', 'message': msg_data})
    return JsonResponse({'status': 'ok', 'message': msg_data})


@require_GET
def getMessages(request, room):
    room_details = get_object_or_404(Room, name=room)
    session_username, chat_user = _get_authorized_member(request, room_details)
    if not session_username:
        return JsonResponse({'error': 'Unauthorized for this room.'}, status=403)

    if chat_user:
        chat_user.last_seen = timezone.now()
        chat_user.save(update_fields=['last_seen'])

    qs = (
        Message.objects.filter(room=room_details)
        .select_related('reply_to')
        .prefetch_related('reactions')
    )
    after_id = request.GET.get('after_id')
    before_id = request.GET.get('before_id')
    limit_param = request.GET.get('limit')

    has_more = False
    if after_id and after_id.isdigit():
        messages = list(qs.filter(id__gt=int(after_id)).order_by('date', 'id'))
    elif before_id and before_id.isdigit():
        limit = min(int(limit_param), 100) if (limit_param and limit_param.isdigit()) else 50
        batch = list(qs.filter(id__lt=int(before_id)).order_by('-date', '-id')[: limit + 1])
        has_more = len(batch) > limit
        messages = list(reversed(batch[:limit]))
    elif limit_param and limit_param.isdigit():
        limit = min(int(limit_param), 100)
        batch = list(qs.order_by('-date', '-id')[: limit + 1])
        has_more = len(batch) > limit
        messages = list(reversed(batch[:limit]))
    else:
        messages = list(qs.order_by('date', 'id'))

    avatar_map = build_avatar_map(room_details.id)
    max_other_read_id = get_room_read_watermark(room_details.id, exclude_username=session_username)
    return JsonResponse({
        'messages': [
            serialize_message(m, avatar_map=avatar_map, max_other_read_id=max_other_read_id)
            for m in messages
        ],
        'has_more': has_more,
        'max_other_read_id': max_other_read_id,
    })


@require_POST
def edit_message(request, message_id):
    msg = get_object_or_404(Message, id=message_id)
    authorized = request.session.get('authorized_rooms', {})
    if authorized.get(str(msg.room_id)) != msg.user:
        return JsonResponse({'error': 'You can only edit your own messages.'}, status=403)

    new_value = request.POST.get('message', '').strip()
    if not new_value:
        return JsonResponse({'error': 'Message cannot be empty.'}, status=400)

    msg.value = new_value
    msg.edited_at = timezone.now()
    msg.save(update_fields=['value', 'edited_at'])
    msg_data = serialize_message(
        msg,
        avatar_map=build_avatar_map(msg.room_id),
        max_other_read_id=get_room_read_watermark(msg.room_id, exclude_username=msg.user),
    )
    _broadcast_room_event(msg.room_id, {'type': 'message_updated', 'message': msg_data})
    return JsonResponse({'status': 'ok', 'message': msg_data})


@require_POST
def delete_message(request, message_id):
    msg = get_object_or_404(Message, id=message_id)
    authorized = request.session.get('authorized_rooms', {})
    session_username = authorized.get(str(msg.room_id))
    is_owner = bool(msg.room.creator and msg.room.creator == session_username)
    if not session_username or (session_username != msg.user and not is_owner):
        return JsonResponse({'error': 'You can only delete your own messages.'}, status=403)

    room_id = msg.room_id
    deleted_id = msg.id
    msg.delete()
    _broadcast_room_event(room_id, {'type': 'message_deleted', 'message_id': deleted_id})
    return JsonResponse({'status': 'ok', 'message_id': deleted_id})


@require_POST
def toggle_reaction(request, message_id):
    msg = get_object_or_404(Message, id=message_id)
    session_username, _ = _get_authorized_member(request, msg.room)
    if not session_username:
        return JsonResponse({'error': 'Unauthorized for this room.'}, status=403)

    emoji = request.POST.get('emoji', '').strip()[:16]
    if not emoji:
        return JsonResponse({'error': 'Emoji is required.'}, status=400)

    existing = MessageReaction.objects.filter(message=msg, user=session_username, emoji=emoji).first()
    if existing:
        existing.delete()
    else:
        MessageReaction.objects.create(message=msg, user=session_username, emoji=emoji)

    msg.refresh_from_db()
    msg_data = serialize_message(msg, avatar_map=build_avatar_map(msg.room_id))
    _broadcast_room_event(msg.room_id, {
        'type': 'reaction_updated',
        'message_id': msg.id,
        'reactions': msg_data['reactions'],
    })
    return JsonResponse({'status': 'ok', 'message_id': msg.id, 'reactions': msg_data['reactions']})


@require_POST
def toggle_pin(request, message_id):
    msg = get_object_or_404(Message, id=message_id)
    session_username, _ = _get_authorized_member(request, msg.room)
    if not session_username:
        return JsonResponse({'error': 'Unauthorized for this room.'}, status=403)

    if msg.room.creator and msg.room.creator != session_username:
        return JsonResponse({'error': 'Only the room creator can pin or unpin messages.'}, status=403)

    msg.is_pinned = not msg.is_pinned
    msg.save(update_fields=['is_pinned'])
    msg_data = serialize_message(msg, avatar_map=build_avatar_map(msg.room_id))
    _broadcast_room_event(msg.room_id, {'type': 'message_updated', 'message': msg_data})
    return JsonResponse({'status': 'ok', 'message': msg_data})


@require_POST
def mark_read(request, room):
    room_details = get_object_or_404(Room, name=room)
    session_username, chat_user = _get_authorized_member(request, room_details)
    if not session_username:
        return JsonResponse({'error': 'Unauthorized for this room.'}, status=403)

    last_id = request.POST.get('last_message_id', '').strip()
    if last_id.isdigit() and chat_user:
        val = int(last_id)
        if val > chat_user.last_read_message_id:
            chat_user.last_read_message_id = val
            chat_user.last_seen = timezone.now()
            chat_user.save(update_fields=['last_read_message_id', 'last_seen'])
            _broadcast_room_event(room_details.id, {
                'type': 'read_receipt',
                'user': session_username,
                'last_read_message_id': val,
            })
    return JsonResponse({'status': 'ok'})


@require_GET
def dm_messages(request, room, peer):
    room_details = get_object_or_404(Room, name=room)
    session_username, _ = _get_authorized_member(request, room_details)
    if not session_username:
        return JsonResponse({'error': 'Unauthorized for this room.'}, status=403)

    peer_user = ChatUser.objects.filter(room=room_details, username=peer).first()
    if not peer_user:
        return JsonResponse({'error': 'Recipient not found in this room.'}, status=404)

    DirectMessage.objects.filter(
        room=room_details,
        sender=peer,
        recipient=session_username,
        is_read=False,
    ).update(is_read=True)

    qs = DirectMessage.objects.filter(room=room_details).filter(
        Q(sender=session_username, recipient=peer) | Q(sender=peer, recipient=session_username)
    ).order_by('date', 'id')

    avatar_map = build_avatar_map(room_details.id)
    return JsonResponse({'messages': [serialize_dm(m, avatar_map=avatar_map) for m in qs]})


@require_POST
def dm_send(request, room, peer):
    room_details = get_object_or_404(Room, name=room)
    session_username, chat_user = _get_authorized_member(request, room_details)
    if not session_username:
        return JsonResponse({'error': 'Unauthorized for this room.'}, status=403)
    if chat_user and chat_user.is_muted:
        return JsonResponse({'error': 'You are muted in this room.'}, status=403)

    peer_user = ChatUser.objects.filter(room=room_details, username=peer, is_banned=False).first()
    if not peer_user:
        return JsonResponse({'error': 'Recipient not found in this room.'}, status=404)

    text = request.POST.get('message', '').strip()
    uploaded = request.FILES.get('attachment')
    if not text and not uploaded:
        return JsonResponse({'error': 'Message or attachment is required.'}, status=400)

    if is_rate_limited(make_rl_key('msg', room_details.id, session_username), 20, 10):
        return JsonResponse({'error': 'You are sending messages too fast. Please slow down.'}, status=429)

    attachment_type = ''
    attachment_name = ''
    if uploaded:
        attachment_type, err = classify_attachment(uploaded)
        if err:
            return JsonResponse({'error': err}, status=400)
        attachment_name = uploaded.name[:255]

    dm = DirectMessage.objects.create(
        room=room_details,
        sender=session_username,
        recipient=peer,
        value=text,
        attachment=uploaded if uploaded else None,
        attachment_name=attachment_name,
        attachment_type=attachment_type,
    )
    dm_data = serialize_dm(dm, avatar_map=build_avatar_map(room_details.id))
    payload = {'type': 'direct_message', 'message': dm_data}
    _broadcast_group(dm_group_name(room_details.id, peer), payload)
    if peer != session_username:
        _broadcast_group(dm_group_name(room_details.id, session_username), payload)
    return JsonResponse({'status': 'ok', 'message': dm_data})


@require_POST
def update_profile(request, room):
    room_details = get_object_or_404(Room, name=room)
    session_username, chat_user = _get_authorized_member(request, room_details)
    if not session_username or not chat_user:
        return JsonResponse({'error': 'Unauthorized for this room.'}, status=403)

    bio = request.POST.get('bio', chat_user.bio).strip()[:200]
    current_password = request.POST.get('current_password', '')
    new_password = request.POST.get('new_password', '')
    avatar_file = request.FILES.get('avatar')

    if new_password:
        if not check_password(current_password, chat_user.password):
            return JsonResponse({'error': 'Current password is incorrect.'}, status=400)
        chat_user.password = make_password(new_password)

    if avatar_file:
        err = validate_avatar(avatar_file)
        if err:
            return JsonResponse({'error': err}, status=400)
        chat_user.avatar = avatar_file

    chat_user.bio = bio
    chat_user.save()
    return JsonResponse({
        'status': 'ok',
        'bio': chat_user.bio,
        'avatar_url': chat_user.avatar.url if chat_user.avatar else '',
    })


@require_POST
def moderate_room(request, room):
    room_details = get_object_or_404(Room, name=room)
    session_username, _ = _get_authorized_member(request, room_details)
    if not session_username:
        return JsonResponse({'error': 'Unauthorized for this room.'}, status=403)
    if room_details.creator != session_username:
        return JsonResponse({'error': 'Only the room creator can moderate this room.'}, status=403)

    action = request.POST.get('action', '').strip()
    target_username = request.POST.get('username', '').strip()

    if action in ('mute', 'unmute', 'ban', 'unban'):
        if not target_username or target_username == session_username:
            return JsonResponse({'error': 'Select another room member.'}, status=400)
        target = get_object_or_404(ChatUser, room=room_details, username=target_username)
        if action == 'mute':
            target.is_muted = True
        elif action == 'unmute':
            target.is_muted = False
        elif action == 'ban':
            target.is_banned = True
        elif action == 'unban':
            target.is_banned = False
        target.save()
        _broadcast_room_event(room_details.id, {
            'type': 'moderation_event',
            'action': action,
            'target_user': target_username,
        })
        return JsonResponse({'status': 'ok', 'action': action, 'target_user': target_username})

    if action == 'rename_room':
        new_name = request.POST.get('new_name', '').strip()
        if not new_name:
            return JsonResponse({'error': 'New room name cannot be empty.'}, status=400)
        if Room.objects.filter(name=new_name).exclude(id=room_details.id).exists():
            return JsonResponse({'error': 'A room with that name already exists.'}, status=400)
        room_details.name = new_name
        room_details.save(update_fields=['name'])
        return JsonResponse({
            'status': 'ok',
            'redirect_url': f'/{quote(new_name, safe="")}/?{urlencode({"username": session_username})}',
        })

    if action == 'change_password':
        new_pass = request.POST.get('new_password', '')
        if not new_pass:
            return JsonResponse({'error': 'New room password cannot be empty.'}, status=400)
        room_details.password = make_password(new_pass)
        room_details.save(update_fields=['password'])
        return JsonResponse({'status': 'ok'})

    if action == 'delete_room':
        authorized = request.session.get('authorized_rooms', {})
        authorized.pop(str(room_details.id), None)
        request.session['authorized_rooms'] = authorized
        request.session.modified = True
        room_details.delete()
        return JsonResponse({'status': 'ok', 'redirect_url': '/'})

    return JsonResponse({'error': 'Invalid moderation action.'}, status=400)
