from django.urls import path

from apps.documents import views


app_name = 'documents'
urlpatterns = [
    path('', views.index, name='index'),
    path('organizations/', views.organizations, name='organizations'),
    path('events/', views.events, name='events'),
    path('approve-document/', views.approve_document, name='approve-document'),
    path('approvals/', views.approval_items, name='approvals'),
    path('approval-status/<int:item_id>/', views.approval_status, name='approval-status'),
    path('rules/', views.approval_rules, name='rules'),
    path('rules/create/', views.approval_rule_create, name='rule-create'),
    path('rules/<int:rule_id>/edit/', views.approval_rule_edit, name='rule-edit'),
    path('rules/<int:rule_id>/toggle/', views.approval_rule_toggle, name='rule-toggle'),
    path('rules/<int:rule_id>/runs/', views.approval_rule_runs, name='rule-runs'),
]