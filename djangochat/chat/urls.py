from django.urls import path
from . import views

urlpatterns = [
    path('', views.home, name='home'),
    path('checkview', views.checkview, name='checkview'),
    path('send', views.send, name='send'),
    path('editMessage/<int:message_id>/', views.edit_message, name='edit_message'),
    path('deleteMessage/<int:message_id>/', views.delete_message, name='delete_message'),
    path('reactMessage/<int:message_id>/', views.toggle_reaction, name='toggle_reaction'),
    path('pinMessage/<int:message_id>/', views.toggle_pin, name='toggle_pin'),
    path('markRead/<str:room>/', views.mark_read, name='mark_read'),
    path('dm/<str:room>/<str:peer>/', views.dm_messages, name='dm_messages'),
    path('dm/<str:room>/<str:peer>/send/', views.dm_send, name='dm_send'),
    path('profile/<str:room>/update/', views.update_profile, name='update_profile'),
    path('moderate/<str:room>/', views.moderate_room, name='moderate_room'),
    path('leave/<str:room>/', views.leave_room, name='leave'),
    path('getMessages/<str:room>/', views.getMessages, name='getMessages'),
    path('<str:room>/', views.room, name='room'),
]
