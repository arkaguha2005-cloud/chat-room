from django.contrib.auth.hashers import identify_hasher, make_password
from django.db import models
from django.utils import timezone


def ensure_hashed_password(raw_or_hashed):
    """Hash a password unless it is already a recognized Django hash."""
    if not raw_or_hashed:
        return raw_or_hashed
    try:
        identify_hasher(raw_or_hashed)
        return raw_or_hashed
    except ValueError:
        return make_password(raw_or_hashed)


# Create your models here.
class Room(models.Model):
    name = models.CharField(max_length=100, unique=True)
    password = models.CharField(max_length=255, blank=True, default='')
    creator = models.CharField(max_length=150, blank=True, default='')

    def set_password(self, raw_password):
        self.password = make_password(raw_password)

    def __str__(self):
        return self.name


class ChatUser(models.Model):
    username = models.CharField(max_length=150, unique=True)
    password = models.CharField(max_length=255)
    room = models.ForeignKey(Room, on_delete=models.CASCADE, related_name='users')
    bio = models.CharField(max_length=200, blank=True, default='')
    avatar = models.FileField(upload_to='avatars/', null=True, blank=True)
    last_seen = models.DateTimeField(default=timezone.now, blank=True)
    last_read_message_id = models.PositiveIntegerField(default=0)
    is_muted = models.BooleanField(default=False)
    is_banned = models.BooleanField(default=False)
    created_at = models.DateTimeField(default=timezone.now, blank=True)

    def set_password(self, raw_password):
        self.password = make_password(raw_password)

    def __str__(self):
        return f'{self.username} ({self.room.name})'


class Message(models.Model):
    value = models.CharField(max_length=1000000, blank=True, default='')
    date = models.DateTimeField(default=timezone.now, blank=True)
    edited_at = models.DateTimeField(null=True, blank=True)
    is_pinned = models.BooleanField(default=False)
    user = models.CharField(max_length=1000000)
    room = models.ForeignKey(Room, on_delete=models.CASCADE, related_name='messages')
    reply_to = models.ForeignKey(
        'self',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='replies',
    )
    attachment = models.FileField(upload_to='chat_attachments/', null=True, blank=True)
    attachment_name = models.CharField(max_length=255, blank=True, default='')
    attachment_type = models.CharField(max_length=50, blank=True, default='')

    class Meta:
        ordering = ['date', 'id']

    def __str__(self):
        preview = self.value[:40] if self.value else (self.attachment_name or '[attachment]')
        return f'{self.user}: {preview}'


class MessageReaction(models.Model):
    message = models.ForeignKey(Message, on_delete=models.CASCADE, related_name='reactions')
    user = models.CharField(max_length=150)
    emoji = models.CharField(max_length=16)

    class Meta:
        unique_together = ('message', 'user', 'emoji')

    def __str__(self):
        return f'{self.user} reacted {self.emoji} on #{self.message_id}'


class DirectMessage(models.Model):
    room = models.ForeignKey(Room, on_delete=models.CASCADE, related_name='direct_messages')
    sender = models.CharField(max_length=150)
    recipient = models.CharField(max_length=150)
    value = models.TextField(blank=True, default='')
    attachment = models.FileField(upload_to='dm_attachments/', null=True, blank=True)
    attachment_name = models.CharField(max_length=255, blank=True, default='')
    attachment_type = models.CharField(max_length=50, blank=True, default='')
    date = models.DateTimeField(default=timezone.now, blank=True)
    is_read = models.BooleanField(default=False)

    class Meta:
        ordering = ['date', 'id']

    def __str__(self):
        return f'{self.sender} -> {self.recipient}: {self.value[:30]}'
