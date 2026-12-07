from django.contrib import admin
from .models import (
    ChatUser,
    DirectMessage,
    Message,
    MessageReaction,
    Room,
    ensure_hashed_password,
)


class ChatUserInline(admin.TabularInline):
    model = ChatUser
    extra = 0
    fields = ('username', 'password', 'is_muted', 'is_banned', 'last_seen', 'created_at')
    readonly_fields = ('last_seen', 'created_at')


@admin.register(Room)
class RoomAdmin(admin.ModelAdmin):
    list_display = ('id', 'name', 'creator', 'has_password', 'user_count', 'message_count')
    search_fields = ('name', 'creator')
    inlines = [ChatUserInline]

    @admin.display(boolean=True, description='Password Set')
    def has_password(self, obj):
        return bool(obj.password)

    @admin.display(description='Users')
    def user_count(self, obj):
        return obj.users.count()

    @admin.display(description='Messages')
    def message_count(self, obj):
        return obj.messages.count()

    def save_model(self, request, obj, form, change):
        obj.password = ensure_hashed_password(obj.password)
        super().save_model(request, obj, form, change)

    def save_formset(self, request, form, formset, change):
        instances = formset.save(commit=False)
        for instance in instances:
            if isinstance(instance, ChatUser):
                instance.password = ensure_hashed_password(instance.password)
            instance.save()
        for obj in formset.deleted_objects:
            obj.delete()
        formset.save_m2m()


@admin.register(ChatUser)
class ChatUserAdmin(admin.ModelAdmin):
    list_display = (
        'id',
        'username',
        'room',
        'is_muted',
        'is_banned',
        'last_seen',
        'last_read_message_id',
        'created_at',
    )
    list_filter = ('room', 'is_muted', 'is_banned', 'created_at')
    search_fields = ('username', 'room__name')
    readonly_fields = ('last_seen', 'created_at')

    def save_model(self, request, obj, form, change):
        obj.password = ensure_hashed_password(obj.password)
        super().save_model(request, obj, form, change)


@admin.register(Message)
class MessageAdmin(admin.ModelAdmin):
    list_display = ('id', 'user', 'room', 'short_value', 'is_pinned', 'attachment_type', 'date', 'edited_at')
    list_filter = ('room', 'user', 'is_pinned', 'attachment_type', 'date')
    search_fields = ('user', 'value', 'room__name', 'attachment_name')
    readonly_fields = ('date', 'edited_at')

    @admin.display(description='Message')
    def short_value(self, obj):
        text = obj.value or obj.attachment_name or ''
        return text[:60] + ('...' if len(text) > 60 else '')


@admin.register(MessageReaction)
class MessageReactionAdmin(admin.ModelAdmin):
    list_display = ('id', 'message', 'user', 'emoji')
    list_filter = ('emoji',)
    search_fields = ('user', 'emoji')


@admin.register(DirectMessage)
class DirectMessageAdmin(admin.ModelAdmin):
    list_display = ('id', 'room', 'sender', 'recipient', 'short_value', 'is_read', 'date')
    list_filter = ('room', 'is_read', 'date')
    search_fields = ('sender', 'recipient', 'value')
    readonly_fields = ('date',)

    @admin.display(description='Message')
    def short_value(self, obj):
        text = obj.value or obj.attachment_name or ''
        return text[:60] + ('...' if len(text) > 60 else '')
