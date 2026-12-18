from django.urls import path

from ops import views_owner

urlpatterns = [
    path('fix/<int:fix_id>/stop/', views_owner.fix_stop, name='ops_fix_stop'),
    path('pause/<int:pause_id>/', views_owner.pause_decide, name='ops_pause_decide'),
]
