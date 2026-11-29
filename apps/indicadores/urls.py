from django.urls import path

from . import views

app_name = "indicadores"

urlpatterns = [
    path("semaforo/", views.semaforo_agencia, name="agencia"),
    path("workspace/<uuid:workspace_id>/semaforo/", views.semaforo_workspace, name="workspace"),
    path("metricas/", views.metricas_agencia, name="metricas_agencia"),
    path("workspace/<uuid:workspace_id>/metricas/", views.metricas_workspace, name="metricas"),
]
