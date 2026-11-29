import uuid

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("client_portal", "0001_initial"),
        ("composer", "0001_initial"),
        ("workspaces", "0001_initial"),
    ]

    operations = [
        migrations.CreateModel(
            name="ConexionLinkedIn",
            fields=[
                ("id", models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ("composio_user_id", models.CharField(blank=True, default="", max_length=128)),
                ("composio_connected_account_id", models.CharField(blank=True, default="", max_length=128)),
                ("organizacion_urn", models.CharField(blank=True, default="", max_length=128)),
                ("auto_publicar_linkedin", models.BooleanField(default=False)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                (
                    "workspace",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="conexion_linkedin",
                        to="workspaces.workspace",
                    ),
                ),
            ],
            options={"db_table": "client_portal_conexion_linkedin"},
        ),
        migrations.CreateModel(
            name="PublicacionLinkedIn",
            fields=[
                ("id", models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                (
                    "estado",
                    models.CharField(
                        choices=[("publicando", "Publicando"), ("publicada", "Publicada"), ("fallida", "Fallida")],
                        default="publicando",
                        max_length=12,
                    ),
                ),
                ("post_urn", models.CharField(blank=True, default="", max_length=255)),
                ("post_url", models.URLField(blank=True, default="", max_length=500)),
                ("error", models.TextField(blank=True, default="")),
                ("resultado_incierto", models.BooleanField(default=False)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                (
                    "platform_post",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="publicacion_linkedin",
                        to="composer.platformpost",
                    ),
                ),
            ],
            options={"db_table": "client_portal_publicacion_linkedin"},
        ),
    ]
