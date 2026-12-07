import django.db.models.deletion
from django.db import migrations, models


def populate_room_fk(apps, schema_editor):
    Message = apps.get_model('chat', 'Message')
    Room = apps.get_model('chat', 'Room')
    room_ids = set(Room.objects.values_list('id', flat=True))
    rooms_by_name = {r.name: r.id for r in Room.objects.all()}

    for msg in Message.objects.all():
        raw_room = str(msg.room or '').strip()
        target_id = None
        if raw_room.isdigit() and int(raw_room) in room_ids:
            target_id = int(raw_room)
        elif raw_room in rooms_by_name:
            target_id = rooms_by_name[raw_room]

        if target_id is not None:
            msg.room_fk_id = target_id
            msg.save(update_fields=['room_fk'])
        else:
            msg.delete()


def reverse_populate_room_str(apps, schema_editor):
    Message = apps.get_model('chat', 'Message')
    for msg in Message.objects.all():
        msg.room = str(msg.room_fk_id or '')
        msg.save(update_fields=['room'])


class Migration(migrations.Migration):

    dependencies = [
        ('chat', '0003_room_password_chatuser'),
    ]

    operations = [
        migrations.AddField(
            model_name='message',
            name='edited_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='message',
            name='room_fk',
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.CASCADE,
                related_name='messages_tmp',
                to='chat.room',
            ),
        ),
        migrations.RunPython(populate_room_fk, reverse_populate_room_str),
        migrations.RemoveField(
            model_name='message',
            name='room',
        ),
        migrations.RenameField(
            model_name='message',
            old_name='room_fk',
            new_name='room',
        ),
        migrations.AlterField(
            model_name='message',
            name='room',
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.CASCADE,
                related_name='messages',
                to='chat.room',
            ),
        ),
        migrations.AlterModelOptions(
            name='message',
            options={'ordering': ['date', 'id']},
        ),
    ]
