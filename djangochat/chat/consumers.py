import json
from urllib.parse import unquote

from channels.db import database_sync_to_async
from channels.generic.websocket import AsyncWebsocketConsumer
from django.utils import timezone

from chat.models import ChatUser, DirectMessage, Message, MessageReaction, Room
from chat.utils import (
    build_avatar_map,
    dm_group_name,
    get_room_read_watermark,
    is_rate_limited,
    make_rl_key,
    serialize_dm,
    serialize_message,
)

# In-memory online user counts keyed by room_id -> {username: connection_count}.
ROOM_ONLINE_USERS = {}


class ChatConsumer(AsyncWebsocketConsumer):
    """WebSocket consumer handling room chat, DMs, presence, typing, reactions, pins, and read receipts."""

    async def connect(self):
        raw_room = self.scope['url_route']['kwargs']['room_name']
        room_name = unquote(raw_room)
        session = self.scope.get('session')
        authorized = session.get('authorized_rooms', {}) if session else {}

        room_obj = await self._get_room(room_name)
        if not room_obj or str(room_obj.id) not in authorized:
            await self.close(code=4403)
            return

        username = authorized[str(room_obj.id)]
        if await self._is_user_banned(room_obj.id, username):
            await self.close(code=4403)
            return

        self.room_id = room_obj.id
        self.room_name = room_obj.name
        self.room_creator = room_obj.creator
        self.username = username
        self.group_name = f'chat_room_{room_obj.id}'
        self.dm_group = dm_group_name(room_obj.id, username)

        await self.channel_layer.group_add(self.group_name, self.channel_name)
        await self.channel_layer.group_add(self.dm_group, self.channel_name)
        await self.accept()

        await self._touch_last_seen()
        self._track_join()
        await self.channel_layer.group_send(
            self.group_name,
            {
                'type': 'presence',
                'online_users': self._online_users(),
            },
        )

    async def disconnect(self, close_code):
        if not getattr(self, 'group_name', None):
            return

        await self._touch_last_seen()
        self._track_leave()
        await self.channel_layer.group_send(
            self.group_name,
            {
                'type': 'typing_indicator',
                'user': self.username,
                'is_typing': False,
            },
        )
        await self.channel_layer.group_send(
            self.group_name,
            {
                'type': 'presence',
                'online_users': self._online_users(),
            },
        )
        await self.channel_layer.group_discard(self.group_name, self.channel_name)
        if getattr(self, 'dm_group', None):
            await self.channel_layer.group_discard(self.dm_group, self.channel_name)

    async def receive(self, text_data=None, bytes_data=None):
        if not text_data:
            return
        try:
            data = json.loads(text_data)
        except json.JSONDecodeError:
            return

        action = data.get('type')
        if action == 'chat_message':
            text = str(data.get('message', '')).strip()
            if not text:
                return
            if is_rate_limited(make_rl_key('msg', self.room_id, self.username), 20, 10):
                await self.send(text_data=json.dumps({
                    'type': 'error',
                    'error': 'You are sending messages too fast. Please slow down.',
                }))
                return
            msg_data, err = await self._create_message(text, data.get('reply_to_id'))
            if err:
                await self.send(text_data=json.dumps({'type': 'error', 'error': err}))
                return
            await self.channel_layer.group_send(
                self.group_name,
                {'type': 'chat_message', 'message': msg_data},
            )
        elif action == 'typing':
            await self.channel_layer.group_send(
                self.group_name,
                {
                    'type': 'typing_indicator',
                    'user': self.username,
                    'is_typing': bool(data.get('is_typing')),
                },
            )
        elif action == 'edit_message':
            msg_id = data.get('message_id')
            text = str(data.get('message', '')).strip()
            if not msg_id or not text:
                return
            updated = await self._edit_message(msg_id, text)
            if updated:
                await self.channel_layer.group_send(
                    self.group_name,
                    {'type': 'message_updated', 'message': updated},
                )
        elif action == 'delete_message':
            msg_id = data.get('message_id')
            if not msg_id:
                return
            deleted_id = await self._delete_message(msg_id)
            if deleted_id is not None:
                await self.channel_layer.group_send(
                    self.group_name,
                    {'type': 'message_deleted', 'message_id': deleted_id},
                )
        elif action == 'toggle_reaction':
            msg_id = data.get('message_id')
            emoji = str(data.get('emoji', '')).strip()[:16]
            if not msg_id or not emoji:
                return
            reactions = await self._toggle_reaction(msg_id, emoji)
            if reactions is not None:
                await self.channel_layer.group_send(
                    self.group_name,
                    {
                        'type': 'reaction_updated',
                        'message_id': int(msg_id),
                        'reactions': reactions,
                    },
                )
        elif action == 'pin_message':
            msg_id = data.get('message_id')
            if not msg_id:
                return
            updated = await self._toggle_pin(msg_id)
            if updated:
                await self.channel_layer.group_send(
                    self.group_name,
                    {'type': 'message_updated', 'message': updated},
                )
        elif action == 'mark_read':
            last_id = data.get('last_message_id')
            updated_id = await self._mark_read(last_id)
            if updated_id is not None:
                await self.channel_layer.group_send(
                    self.group_name,
                    {
                        'type': 'read_receipt',
                        'user': self.username,
                        'last_read_message_id': updated_id,
                    },
                )
        elif action == 'direct_message':
            recipient = str(data.get('recipient', '')).strip()
            text = str(data.get('message', '')).strip()
            if not recipient or not text:
                return
            if is_rate_limited(make_rl_key('msg', self.room_id, self.username), 20, 10):
                await self.send(text_data=json.dumps({
                    'type': 'error',
                    'error': 'You are sending messages too fast. Please slow down.',
                }))
                return
            dm_data, err = await self._create_dm(recipient, text)
            if err:
                await self.send(text_data=json.dumps({'type': 'error', 'error': err}))
                return
            payload = {'type': 'direct_message', 'message': dm_data}
            await self.channel_layer.group_send(dm_group_name(self.room_id, recipient), payload)
            if recipient != self.username:
                await self.channel_layer.group_send(self.dm_group, payload)

    async def chat_message(self, event):
        await self.send(text_data=json.dumps({
            'type': 'chat_message',
            'message': event['message'],
        }))

    async def typing_indicator(self, event):
        await self.send(text_data=json.dumps({
            'type': 'typing',
            'user': event['user'],
            'is_typing': event['is_typing'],
        }))

    async def message_updated(self, event):
        await self.send(text_data=json.dumps({
            'type': 'message_updated',
            'message': event['message'],
        }))

    async def message_deleted(self, event):
        await self.send(text_data=json.dumps({
            'type': 'message_deleted',
            'message_id': event['message_id'],
        }))

    async def reaction_updated(self, event):
        await self.send(text_data=json.dumps({
            'type': 'reaction_updated',
            'message_id': event['message_id'],
            'reactions': event['reactions'],
        }))

    async def read_receipt(self, event):
        await self.send(text_data=json.dumps({
            'type': 'read_receipt',
            'user': event['user'],
            'last_read_message_id': event['last_read_message_id'],
        }))

    async def direct_message(self, event):
        await self.send(text_data=json.dumps({
            'type': 'direct_message',
            'message': event['message'],
        }))

    async def moderation_event(self, event):
        await self.send(text_data=json.dumps({
            'type': 'moderation_event',
            'action': event['action'],
            'target_user': event['target_user'],
        }))
        if event['action'] == 'ban' and event['target_user'] == self.username:
            await self.close(code=4403)

    async def presence(self, event):
        await self.send(text_data=json.dumps({
            'type': 'presence',
            'online_users': event['online_users'],
        }))

    def _track_join(self):
        room_users = ROOM_ONLINE_USERS.setdefault(self.room_id, {})
        room_users[self.username] = room_users.get(self.username, 0) + 1

    def _track_leave(self):
        room_users = ROOM_ONLINE_USERS.get(self.room_id)
        if not room_users:
            return
        count = room_users.get(self.username, 0) - 1
        if count <= 0:
            room_users.pop(self.username, None)
        else:
            room_users[self.username] = count
        if not room_users:
            ROOM_ONLINE_USERS.pop(self.room_id, None)

    def _online_users(self):
        return sorted(ROOM_ONLINE_USERS.get(self.room_id, {}).keys())

    @database_sync_to_async
    def _get_room(self, room_name):
        return Room.objects.filter(name=room_name).first()

    @database_sync_to_async
    def _is_user_banned(self, room_id, username):
        return ChatUser.objects.filter(room_id=room_id, username=username, is_banned=True).exists()

    @database_sync_to_async
    def _touch_last_seen(self):
        ChatUser.objects.filter(room_id=self.room_id, username=self.username).update(last_seen=timezone.now())

    @database_sync_to_async
    def _create_message(self, text, reply_to_id=None):
        user_obj = ChatUser.objects.filter(room_id=self.room_id, username=self.username).first()
        if user_obj:
            if user_obj.is_banned:
                return None, 'You are banned from this room.'
            if user_obj.is_muted:
                return None, 'You are muted in this room.'

        reply_to = None
        if reply_to_id:
            try:
                reply_to = Message.objects.filter(id=int(reply_to_id), room_id=self.room_id).first()
            except (TypeError, ValueError):
                reply_to = None

        msg = Message.objects.create(
            value=text,
            user=self.username,
            room_id=self.room_id,
            reply_to=reply_to,
        )
        if user_obj:
            user_obj.last_seen = timezone.now()
            user_obj.last_read_message_id = max(user_obj.last_read_message_id, msg.id)
            user_obj.save(update_fields=['last_seen', 'last_read_message_id'])

        return serialize_message(
            msg,
            avatar_map=build_avatar_map(self.room_id),
            max_other_read_id=get_room_read_watermark(self.room_id, exclude_username=self.username),
        ), None

    @database_sync_to_async
    def _edit_message(self, msg_id, text):
        try:
            msg_id_int = int(msg_id)
        except (TypeError, ValueError):
            return None
        msg = (
            Message.objects.filter(id=msg_id_int, room_id=self.room_id, user=self.username)
            .select_related('reply_to')
            .prefetch_related('reactions')
            .first()
        )
        if not msg:
            return None
        msg.value = text
        msg.edited_at = timezone.now()
        msg.save(update_fields=['value', 'edited_at'])
        return serialize_message(
            msg,
            avatar_map=build_avatar_map(self.room_id),
            max_other_read_id=get_room_read_watermark(self.room_id, exclude_username=self.username),
        )

    @database_sync_to_async
    def _delete_message(self, msg_id):
        try:
            msg_id_int = int(msg_id)
        except (TypeError, ValueError):
            return None
        msg = Message.objects.filter(id=msg_id_int, room_id=self.room_id).first()
        if not msg:
            return None
        if msg.user != self.username and self.room_creator != self.username:
            return None
        deleted_id = msg.id
        msg.delete()
        return deleted_id

    @database_sync_to_async
    def _toggle_reaction(self, msg_id, emoji):
        try:
            msg_id_int = int(msg_id)
        except (TypeError, ValueError):
            return None
        msg = Message.objects.filter(id=msg_id_int, room_id=self.room_id).first()
        if not msg:
            return None
        existing = MessageReaction.objects.filter(message=msg, user=self.username, emoji=emoji).first()
        if existing:
            existing.delete()
        else:
            MessageReaction.objects.create(message=msg, user=self.username, emoji=emoji)
        return serialize_message(msg)['reactions']

    @database_sync_to_async
    def _toggle_pin(self, msg_id):
        try:
            msg_id_int = int(msg_id)
        except (TypeError, ValueError):
            return None
        if self.room_creator and self.room_creator != self.username:
            return None
        msg = (
            Message.objects.filter(id=msg_id_int, room_id=self.room_id)
            .select_related('reply_to')
            .prefetch_related('reactions')
            .first()
        )
        if not msg:
            return None
        msg.is_pinned = not msg.is_pinned
        msg.save(update_fields=['is_pinned'])
        return serialize_message(
            msg,
            avatar_map=build_avatar_map(self.room_id),
            max_other_read_id=get_room_read_watermark(self.room_id, exclude_username=self.username),
        )

    @database_sync_to_async
    def _mark_read(self, last_id):
        try:
            val = int(last_id)
        except (TypeError, ValueError):
            return None
        user_obj = ChatUser.objects.filter(room_id=self.room_id, username=self.username).first()
        if not user_obj or val <= user_obj.last_read_message_id:
            return None
        user_obj.last_read_message_id = val
        user_obj.last_seen = timezone.now()
        user_obj.save(update_fields=['last_read_message_id', 'last_seen'])
        return val

    @database_sync_to_async
    def _create_dm(self, recipient, text):
        user_obj = ChatUser.objects.filter(room_id=self.room_id, username=self.username).first()
        if user_obj and user_obj.is_muted:
            return None, 'You are muted in this room.'
        peer = ChatUser.objects.filter(room_id=self.room_id, username=recipient, is_banned=False).first()
        if not peer:
            return None, 'Recipient not found in this room.'
        dm = DirectMessage.objects.create(
            room_id=self.room_id,
            sender=self.username,
            recipient=recipient,
            value=text,
        )
        return serialize_dm(dm, avatar_map=build_avatar_map(self.room_id)), None
