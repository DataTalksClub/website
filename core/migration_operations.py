"""Portable zero-downtime migration operations.

On PostgreSQL, ``AddIndexConcurrently`` builds and drops indexes with
``CONCURRENTLY`` (requiring ``atomic = False`` on the migration) so production
writes are never blocked by a table lock. On SQLite (local development and
ordinary CI), it falls back to standard ``AddIndex`` DDL so every migration
stays backend-portable while keeping identical index definitions in model
state.
"""

from __future__ import annotations

from django.db import NotSupportedError, migrations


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
