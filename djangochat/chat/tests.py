import tempfile

from channels.testing import WebsocketCommunicator
from django.contrib.auth.hashers import make_password
from django.contrib.auth.models import User
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase, TransactionTestCase, override_settings

from chat.models import ChatUser, DirectMessage, Message, MessageReaction, Room
from djangochat.asgi import application


class ChatViewsAndAuthTests(TestCase):
    def setUp(self):
        cache.clear()
        self.client = Client()

    def test_room_and_user_creation_and_login_isolation(self):
        resp = self.client.post(
            '/checkview',
            {
                'room_name': 'alpha room',
                'room_password': 'roompass',
                'username': 'alice',
                'user_password': 'alicepass',
            },
            follow=True,
        )
        self.assertEqual(resp.status_code, 200)
        room = Room.objects.get(name='alpha room')
        user = ChatUser.objects.get(username='alice')
        self.assertEqual(user.room, room)
        self.assertEqual(room.creator, 'alice')

        # Wrong room password fails
        other_client = Client()
        bad_room = other_client.post('/checkview', {
            'room_name': 'alpha room',
            'room_password': 'wrong',
            'username': 'alice',
            'user_password': 'alicepass',
        })
        self.assertContains(bad_room, 'Incorrect room password.')

        # Wrong user password fails
        bad_user = other_client.post('/checkview', {
            'room_name': 'alpha room',
            'room_password': 'roompass',
            'username': 'alice',
            'user_password': 'wrong',
        })
        self.assertContains(bad_user, 'Incorrect user password.')

        # Existing user cannot log into another (or new) room; no orphan room created
        wrong_room = other_client.post('/checkview', {
            'room_name': 'beta room',
            'room_password': 'betapass',
            'username': 'alice',
            'user_password': 'alicepass',
        })
        self.assertContains(wrong_room, 'only allowed to log in to room')
        self.assertFalse(Room.objects.filter(name='beta room').exists())

    def test_auth_modes_and_login_rate_limiting(self):
        # Login mode rejects unknown room
        r_missing = self.client.post('/checkview', {
            'room_name': 'ghost',
            'room_password': '123',
            'username': 'alice',
            'user_password': '123',
            'auth_mode': 'login',
        })
        self.assertContains(r_missing, 'does not exist')

        # Sign up creates room & user
        self.client.post('/checkview', {
            'room_name': 'club',
            'room_password': 'rpass',
            'username': 'alice',
            'user_password': 'upass',
            'auth_mode': 'register',
        })

        # Sign up rejects already-registered username
        c2 = Client()
        r_dup = c2.post('/checkview', {
            'room_name': 'club',
            'room_password': 'rpass',
            'username': 'alice',
            'user_password': 'upass',
            'auth_mode': 'register',
        })
        self.assertContains(r_dup, 'already registered')

        # Rate limiting blocks after 10 wrong password attempts
        for _ in range(10):
            c2.post('/checkview', {
                'room_name': 'club',
                'room_password': 'wrong',
                'username': 'alice',
                'user_password': 'upass',
                'auth_mode': 'login',
            })
        r_locked = c2.post('/checkview', {
            'room_name': 'club',
            'room_password': 'rpass',
            'username': 'alice',
            'user_password': 'upass',
            'auth_mode': 'login',
        })
        self.assertContains(r_locked, 'Too many failed login attempts')

    def test_session_authorization_and_message_crud(self):
        self.client.post('/checkview', {
            'room_name': 'lobby',
            'room_password': 'r1',
            'username': 'alice',
            'user_password': 'p1',
        })
        room = Room.objects.get(name='lobby')

        # Unauthenticated client cannot view or query/send messages
        anon = Client()
        self.assertEqual(anon.get('/lobby/').status_code, 302)
        self.assertEqual(anon.get('/getMessages/lobby/').status_code, 403)
        self.assertEqual(anon.post('/send', {'username': 'alice', 'room_id': str(room.id), 'message': 'hi'}).status_code, 403)

        # Authenticated send, edit, incremental fetch, delete
        r_send = self.client.post('/send', {
            'username': 'alice',
            'room_id': str(room.id),
            'message': 'first msg',
        })
        self.assertEqual(r_send.status_code, 200)
        msg_id = r_send.json()['message']['id']

        r_send2 = self.client.post('/send', {
            'username': 'alice',
            'room_id': str(room.id),
            'message': 'second msg',
        })
        self.assertEqual(r_send2.status_code, 200)

        inc = self.client.get(f'/getMessages/lobby/?after_id={msg_id}').json()
        self.assertEqual(len(inc['messages']), 1)
        self.assertEqual(inc['messages'][0]['value'], 'second msg')

        # Bob logs into same room and cannot edit/delete Alice's message
        bob = Client()
        bob.post('/checkview', {
            'room_name': 'lobby',
            'room_password': 'r1',
            'username': 'bob',
            'user_password': 'p2',
        })
        self.assertEqual(bob.post(f'/editMessage/{msg_id}/', {'message': 'hacked'}).status_code, 403)
        self.assertEqual(bob.post(f'/deleteMessage/{msg_id}/').status_code, 403)

        # Alice can edit and delete her own message
        r_edit = self.client.post(f'/editMessage/{msg_id}/', {'message': 'updated msg'})
        self.assertEqual(r_edit.status_code, 200)
        self.assertEqual(r_edit.json()['message']['value'], 'updated msg')
        self.assertIsNotNone(r_edit.json()['message']['edited_at'])

        r_del = self.client.post(f'/deleteMessage/{msg_id}/')
        self.assertEqual(r_del.status_code, 200)
        self.assertFalse(Message.objects.filter(id=msg_id).exists())

        # Leaving clears room authorization
        self.client.post('/leave/lobby/')
        self.assertEqual(self.client.get('/getMessages/lobby/').status_code, 403)

    def test_attachments_replies_reactions_pagination_read_dms_profile_moderation(self):
        with tempfile.TemporaryDirectory() as tmp_media:
            with override_settings(MEDIA_ROOT=tmp_media):
                alice = Client()
                bob = Client()
                alice.post('/checkview', {
                    'room_name': 'team',
                    'room_password': 'rp',
                    'username': 'alice',
                    'user_password': 'ap',
                })
                bob.post('/checkview', {
                    'room_name': 'team',
                    'room_password': 'rp',
                    'username': 'bob',
                    'user_password': 'bp',
                })
                room = Room.objects.get(name='team')

                # Upload attachment + reply + reaction
                img = SimpleUploadedFile('pic.png', b'\x89PNG\r\n\x1a\n', content_type='image/png')
                r1 = alice.post('/send', {
                    'username': 'alice',
                    'room_id': str(room.id),
                    'message': 'look at this',
                    'attachment': img,
                })
                self.assertEqual(r1.status_code, 200)
                m1_id = r1.json()['message']['id']
                self.assertEqual(r1.json()['message']['attachment']['type'], 'image')

                r2 = bob.post('/send', {
                    'username': 'bob',
                    'room_id': str(room.id),
                    'message': 'nice @alice',
                    'reply_to_id': str(m1_id),
                })
                self.assertEqual(r2.status_code, 200)
                m2_id = r2.json()['message']['id']
                self.assertEqual(r2.json()['message']['reply_to']['id'], m1_id)

                # Reaction toggle
                react_resp = bob.post(f'/reactMessage/{m1_id}/', {'emoji': '👍'})
                self.assertEqual(react_resp.status_code, 200)
                self.assertEqual(react_resp.json()['reactions'][0]['count'], 1)

                # Pagination
                paged = alice.get('/getMessages/team/?limit=1').json()
                self.assertTrue(paged['has_more'])
                self.assertEqual(len(paged['messages']), 1)
                self.assertEqual(paged['messages'][0]['id'], m2_id)
                older = alice.get(f'/getMessages/team/?before_id={m2_id}&limit=1').json()
                self.assertFalse(older['has_more'])
                self.assertEqual(older['messages'][0]['id'], m1_id)

                # Read receipts
                bob.post('/markRead/team/', {'last_message_id': str(m1_id)})
                alice_view = alice.get('/getMessages/team/').json()
                self.assertTrue(alice_view['messages'][0]['is_read'])

                # Pinning & Moderation (Bob forbidden, Alice allowed)
                self.assertEqual(bob.post(f'/pinMessage/{m1_id}/').status_code, 403)
                pin_resp = alice.post(f'/pinMessage/{m1_id}/')
                self.assertEqual(pin_resp.status_code, 200)
                self.assertTrue(pin_resp.json()['message']['is_pinned'])

                # Direct messages
                dm_send = alice.post('/dm/team/bob/send/', {'message': 'hey bob privately'})
                self.assertEqual(dm_send.status_code, 200)
                dm_list = bob.get('/dm/team/alice/').json()
                self.assertEqual(len(dm_list['messages']), 1)
                self.assertEqual(dm_list['messages'][0]['value'], 'hey bob privately')

                # Profile & password update
                av = SimpleUploadedFile('av.png', b'\x89PNG\r\n\x1a\n', content_type='image/png')
                prof = bob.post('/profile/team/update/', {
                    'bio': 'Coffee lover',
                    'current_password': 'bp',
                    'new_password': 'bp2',
                    'avatar': av,
                })
                self.assertEqual(prof.status_code, 200)
                self.assertEqual(prof.json()['bio'], 'Coffee lover')
                self.assertTrue(prof.json()['avatar_url'])

                # Moderation: mute Bob blocks sending, unmute restores, ban blocks login
                self.assertEqual(bob.post('/moderate/team/', {'action': 'mute', 'username': 'alice'}).status_code, 403)
                self.assertEqual(alice.post('/moderate/team/', {'action': 'mute', 'username': 'bob'}).status_code, 200)
                self.assertEqual(bob.post('/send', {'username': 'bob', 'room_id': str(room.id), 'message': 'muted'}).status_code, 403)
                self.assertEqual(alice.post('/moderate/team/', {'action': 'ban', 'username': 'bob'}).status_code, 200)
                self.assertEqual(bob.get('/team/').status_code, 302)

    def test_foreign_key_cascade_and_admin_views(self):
        room = Room.objects.create(name='adminroom', password=make_password('pass'), creator='charlie')
        ChatUser.objects.create(username='charlie', password=make_password('cpass'), room=room)
        msg = Message.objects.create(value='hello', user='charlie', room=room)
        MessageReaction.objects.create(message=msg, user='charlie', emoji='🔥')
        DirectMessage.objects.create(room=room, sender='charlie', recipient='charlie', value='note')

        su = User.objects.create_superuser('testadmin', 'admin@example.com', 'adminpass')
        self.client.force_login(su)
        self.assertEqual(self.client.get('/admin/chat/room/').status_code, 200)
        self.assertEqual(self.client.get('/admin/chat/chatuser/').status_code, 200)
        self.assertEqual(self.client.get('/admin/chat/message/').status_code, 200)
        self.assertEqual(self.client.get('/admin/chat/messagereaction/').status_code, 200)
        self.assertEqual(self.client.get('/admin/chat/directmessage/').status_code, 200)

        room.delete()
        self.assertEqual(ChatUser.objects.count(), 0)
        self.assertEqual(Message.objects.count(), 0)
        self.assertEqual(MessageReaction.objects.count(), 0)
        self.assertEqual(DirectMessage.objects.count(), 0)


class ChatWebSocketTests(TransactionTestCase):
    def setUp(self):
        cache.clear()

    async def test_websocket_auth_messaging_typing_edit_delete_reactions_dm(self):
        # Unauthorized WebSocket connection closes with 4403
        unauth = WebsocketCommunicator(application, '/ws/chat/wsroom/')
        connected, code = await unauth.connect()
        self.assertFalse(connected)
        self.assertEqual(code, 4403)

        # Authenticate via Django test client to get a valid session cookie
        client = Client()
        await self._post_checkview(client, 'wsroom', 'rpass', 'alice', 'apass')
        cookie_header = f"sessionid={client.cookies['sessionid'].value}".encode()

        comm = WebsocketCommunicator(
            application,
            '/ws/chat/wsroom/',
            headers=[(b'cookie', cookie_header)],
        )
        connected, _ = await comm.connect()
        self.assertTrue(connected)

        presence_ev = await comm.receive_json_from()
        self.assertEqual(presence_ev['type'], 'presence')
        self.assertIn('alice', presence_ev['online_users'])

        await comm.send_json_to({'type': 'typing', 'is_typing': True})
        typing_ev = await comm.receive_json_from()
        self.assertEqual(typing_ev, {'type': 'typing', 'user': 'alice', 'is_typing': True})

        await comm.send_json_to({'type': 'chat_message', 'message': 'hello ws'})
        msg_ev = await comm.receive_json_from()
        self.assertEqual(msg_ev['type'], 'chat_message')
        self.assertEqual(msg_ev['message']['value'], 'hello ws')
        msg_id = msg_ev['message']['id']

        await comm.send_json_to({'type': 'toggle_reaction', 'message_id': msg_id, 'emoji': '🔥'})
        react_ev = await comm.receive_json_from()
        self.assertEqual(react_ev['type'], 'reaction_updated')
        self.assertEqual(react_ev['reactions'][0]['emoji'], '🔥')

        await comm.send_json_to({'type': 'direct_message', 'recipient': 'alice', 'message': 'self dm'})
        dm_ev = await comm.receive_json_from()
        self.assertEqual(dm_ev['type'], 'direct_message')
        self.assertEqual(dm_ev['message']['value'], 'self dm')

        await comm.send_json_to({'type': 'edit_message', 'message_id': msg_id, 'message': 'edited ws'})
        edit_ev = await comm.receive_json_from()
        self.assertEqual(edit_ev['type'], 'message_updated')
        self.assertEqual(edit_ev['message']['value'], 'edited ws')

        await comm.send_json_to({'type': 'delete_message', 'message_id': msg_id})
        del_ev = await comm.receive_json_from()
        self.assertEqual(del_ev, {'type': 'message_deleted', 'message_id': msg_id})

        await comm.disconnect()

    @staticmethod
    async def _post_checkview(client, room_name, room_password, username, user_password):
        from asgiref.sync import sync_to_async
        await sync_to_async(client.post)('/checkview', {
            'room_name': room_name,
            'room_password': room_password,
            'username': username,
            'user_password': user_password,
        })
