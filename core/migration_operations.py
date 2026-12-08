"""Portable zero-downtime migration operations.

On PostgreSQL, ``AddIndexConcurrently`` builds and drops indexes with
``CONCURRENTLY`` (requiring ``atomic = False`` on the migration) so production
writes are never blocked by a table lock. On SQLite (local development and
ordinary CI), it falls back to standard ``AddIndex`` DDL so every migration
stays backend-portable while keeping identical index definitions in model
state.
"""

from __future__ import annotations

from django.db import NotSupportedError, migrations, models


class AddIndexConcurrently(migrations.AddIndex):
    """Create/drop an index with ``CONCURRENTLY`` on PostgreSQL, normally elsewhere."""

    atomic = False

    def describe(self) -> str:
        return (
            f"Concurrently create index {self.index.name} on field(s) "
            f"{', '.join(self.index.fields)} of model {self.model_name}"
        )

    def _ensure_not_in_transaction(self, schema_editor) -> None:
        if schema_editor.connection.in_atomic_block:
            raise NotSupportedError(
                f"The {self.__class__.__name__} operation cannot be executed inside a "
                "transaction (set atomic = False on the Migration)."
            )

    def database_forwards(self, app_label, schema_editor, from_state, to_state) -> None:
        if schema_editor.connection.vendor == "postgresql":
            self._ensure_not_in_transaction(schema_editor)
            model = to_state.apps.get_model(app_label, self.model_name)
            if self.allow_migrate_model(schema_editor.connection.alias, model):
                schema_editor.add_index(model, self.index, concurrently=True)
            return
        super().database_forwards(app_label, schema_editor, from_state, to_state)

    def database_backwards(self, app_label, schema_editor, from_state, to_state) -> None:
        if schema_editor.connection.vendor == "postgresql":
            self._ensure_not_in_transaction(schema_editor)
            model = from_state.apps.get_model(app_label, self.model_name)
            if self.allow_migrate_model(schema_editor.connection.alias, model):
                schema_editor.remove_index(model, self.index, concurrently=True)
            return
        super().database_backwards(app_label, schema_editor, from_state, to_state)


class AddUniqueConstraintConcurrently(migrations.AddConstraint):
    """Create/drop a unique constraint via ``CREATE UNIQUE INDEX CONCURRENTLY`` on PostgreSQL."""

    atomic = False
    model_name: str
    constraint: models.UniqueConstraint

    def describe(self) -> str:
        return (
            f"Concurrently create unique constraint {self.constraint.name} on model "
            f"{self.model_name}"
        )

    def _ensure_not_in_transaction(self, schema_editor) -> None:
        if schema_editor.connection.in_atomic_block:
            raise NotSupportedError(
                f"The {self.__class__.__name__} operation cannot be executed inside a "
                "transaction (set atomic = False on the Migration)."
            )

    def _column_names(self, model) -> list[str]:
        return [model._meta.get_field(field_name).column for field_name in self.constraint.fields]

    def database_forwards(self, app_label, schema_editor, from_state, to_state) -> None:
        model = to_state.apps.get_model(app_label, self.model_name)
        if not self.allow_migrate_model(schema_editor.connection.alias, model):
            return

        table = model._meta.db_table
        name = self.constraint.name
        columns = ", ".join(self._column_names(model))
        if schema_editor.connection.vendor == "postgresql":
            self._ensure_not_in_transaction(schema_editor)
            with schema_editor.connection.cursor() as cursor:
                cursor.execute(
                    f"CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS {name} ON {table} ({columns})"
                )
                cursor.execute(
                    f"""
                    DO $$
                    BEGIN
                        IF NOT EXISTS (
                            SELECT 1
                            FROM pg_constraint
                            WHERE conname = '{name}'
                              AND conrelid = '{table}'::regclass
                        ) THEN
                            ALTER TABLE {table}
                            ADD CONSTRAINT {name}
                            UNIQUE USING INDEX {name};
                        END IF;
                    END $$;
                    """
                )
            return

        with schema_editor.connection.cursor() as cursor:
            cursor.execute(f"CREATE UNIQUE INDEX IF NOT EXISTS {name} ON {table} ({columns})")

    def database_backwards(self, app_label, schema_editor, from_state, to_state) -> None:
        model = from_state.apps.get_model(app_label, self.model_name)
        if not self.allow_migrate_model(schema_editor.connection.alias, model):
            return

        table = model._meta.db_table
        name = self.constraint.name
        if schema_editor.connection.vendor == "postgresql":
            self._ensure_not_in_transaction(schema_editor)
            with schema_editor.connection.cursor() as cursor:
                cursor.execute(f"ALTER TABLE {table} DROP CONSTRAINT IF EXISTS {name}")
                cursor.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {name}")
            return

        with schema_editor.connection.cursor() as cursor:
            cursor.execute(f"DROP INDEX IF EXISTS {name}")


class RemoveIndexConcurrently(migrations.RemoveIndex):
    """Drop/recreate an index with ``CONCURRENTLY`` on PostgreSQL, normally elsewhere."""

    atomic = False

    def describe(self) -> str:
        return f"Concurrently remove index {self.name} from {self.model_name}"

    def _ensure_not_in_transaction(self, schema_editor) -> None:
        if schema_editor.connection.in_atomic_block:
            raise NotSupportedError(
                f"The {self.__class__.__name__} operation cannot be executed inside a "
                "transaction (set atomic = False on the Migration)."
            )

    def database_forwards(self, app_label, schema_editor, from_state, to_state) -> None:
        if schema_editor.connection.vendor == "postgresql":
            self._ensure_not_in_transaction(schema_editor)
            model = from_state.apps.get_model(app_label, self.model_name)
            if self.allow_migrate_model(schema_editor.connection.alias, model):
                index = from_state.models[app_label, self.model_name_lower].get_index_by_name(
                    self.name
                )
                schema_editor.remove_index(model, index, concurrently=True)
            return
        super().database_forwards(app_label, schema_editor, from_state, to_state)

    def database_backwards(self, app_label, schema_editor, from_state, to_state) -> None:
        if schema_editor.connection.vendor == "postgresql":
            self._ensure_not_in_transaction(schema_editor)
            model = to_state.apps.get_model(app_label, self.model_name)
            if self.allow_migrate_model(schema_editor.connection.alias, model):
                index = to_state.models[app_label, self.model_name_lower].get_index_by_name(
                    self.name
                )
                schema_editor.add_index(model, index, concurrently=True)
            return
        super().database_backwards(app_label, schema_editor, from_state, to_state)
