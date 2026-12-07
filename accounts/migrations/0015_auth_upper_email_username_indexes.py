from django.db import migrations, models
from django.db.models.functions import Upper


class AddIndexConcurrentlyOnPostgres(migrations.AddIndex):
    """Create indexes concurrently on PostgreSQL (zero write locks) and
    normally on SQLite (for local/unit tests)."""

    atomic = False

    def database_forwards(self, app_label, schema_editor, from_state, to_state):
        model = to_state.apps.get_model(app_label, self.model_name)
        if not self.allow_migrate_model(schema_editor.connection.alias, model):
            return
        if schema_editor.connection.vendor == "postgresql":
            schema_editor.add_index(model, self.index, concurrently=True)
        else:
            schema_editor.add_index(model, self.index)

    def database_backwards(self, app_label, schema_editor, from_state, to_state):
        model = from_state.apps.get_model(app_label, self.model_name)
        if not self.allow_migrate_model(schema_editor.connection.alias, model):
            return
        if schema_editor.connection.vendor == "postgresql":
            schema_editor.remove_index(model, self.index, concurrently=True)
        else:
            schema_editor.remove_index(model, self.index)


def _create_emailaddress_upper_index(apps, schema_editor):
    del apps
    if schema_editor.connection.vendor != "postgresql":
        return
    with schema_editor.connection.cursor() as cursor:
        cursor.execute(
            "CREATE INDEX CONCURRENTLY IF NOT EXISTS account_emailaddr_upper_idx "
            "ON public.account_emailaddress USING btree (UPPER((email)::text))"
        )


def _drop_emailaddress_upper_index(apps, schema_editor):
    del apps
    if schema_editor.connection.vendor != "postgresql":
        return
    with schema_editor.connection.cursor() as cursor:
        cursor.execute("DROP INDEX CONCURRENTLY IF EXISTS account_emailaddr_upper_idx")


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("accounts", "0014_user_session"),
        ("account", "0009_emailaddress_unique_primary_email"),
    ]

    operations = [
        AddIndexConcurrentlyOnPostgres(
            model_name="user",
            index=models.Index(Upper("email"), name="accounts_user_email_upper_idx"),
        ),
        AddIndexConcurrentlyOnPostgres(
            model_name="user",
            index=models.Index(Upper("username"), name="accounts_user_uname_upper_idx"),
        ),
        migrations.RunPython(
            _create_emailaddress_upper_index,
            _drop_emailaddress_upper_index,
        ),
    ]
