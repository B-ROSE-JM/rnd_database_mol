from django.urls import path
from . import views

app_name = 'om'

urlpatterns = [
    path('', views.om_list, name='list'),
    path('add/', views.om_add, name='add'),
    path('export/', views.om_export, name='export'),
    path('smiles-preview/', views.om_smiles_preview, name='smiles_preview'),
    path('<int:pk>/smiles-preview/', views.om_smiles_preview_by_material, name='smiles_preview_by_material'),
    path('<int:pk>/edit/', views.om_edit, name='edit'),
    path('<int:pk>/delete/', views.om_delete, name='delete'),
    path('batch-import/', views.om_batch_import, name='batch_import'),
    path('batch-delete/', views.om_batch_delete, name='batch_delete'),
]
