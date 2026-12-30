from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from django.conf import settings

from accounts.services.oauth_providers import SUPPORTED_PROVIDERS
from content.resource_page_settings import TEXT_LIMITS
from core.capabilities import ConcurrencyPolicy, IdempotencyPolicy
from core.configuration import registered_operational_settings
from core.operational_settings import OPERATIONAL_SETTING_KEYS
from courses.launch_schemas import launch_command_schema, launch_parameters
from management_registry import CAPABILITY_REGISTRY
from slack_access.schemas import slack_parameters, slack_schemas

SCHEMA_PATH = Path(settings.BASE_DIR) / "_docs/api/admin-openapi.json"
ADMIN_API_PREFIX = "/api/v1/admin"


def _resource_page_schemas() -> dict[str, Any]:
    fields: dict[str, Any] = {
        name: {"type": "string", "maxLength": limit} for name, limit in TEXT_LIMITS.items()
    }
    return {
        "ResourcePageResponse": {
            "type": "object",
            "required": ["slug", "page_url", "delivery_kind", *fields],
            "properties": {
                "slug": {"type": "string"},
                "page_url": {"type": "string", "format": "uri"},
                "delivery_kind": {"type": "string", "enum": ["generated_pdf", "redirect"]},
                **fields,
                "changed": {"type": "array", "items": {"type": "string", "enum": list(fields)}},
                "dry_run": {"type": "boolean"},
            },
        },
        "ResourcePageListResponse": {
            "type": "object",
            "required": ["resources"],
            "properties": {
                "resources": {
                    "type": "array",
                    "items": {"$ref": "#/components/schemas/ResourcePageResponse"},
                },
            },
        },
        "ResourcePageUpdateRequest": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                **{
                    name: {**schema, "type": [schema["type"], "null"]}
                    for name, schema in fields.items()
                },
                "dry_run": {"type": "boolean", "default": False},
            },
        },
    }


def _project_repo_schemas() -> dict[str, Any]:
    statuses = ["available", "not_found", "private", "unknown"]
    timestamp = {"type": ["string", "null"], "format": "date-time"}
    row = {
        "type": "object",
        "required": ["id", "course", "cohort", "project", "repo", "github_link", "repo_status"],
        "properties": {
            "id": {"type": "integer"},
            "course": {"type": "string"},
            "cohort": {"type": "string"},
            "project": {"type": "string"},
            "repo": {"type": "string", "description": "owner/name; empty for a non-GitHub link"},
            "github_link": {"type": "string"},
            "repo_status": {"type": "string", "enum": statuses},
            "repo_status_checked_at": timestamp,
            "repo_status_failed_at": timestamp,
            "updated_submission_ids": {"type": "array", "items": {"type": "integer"}},
        },
    }
    return {
        "ProjectRepoResponse": row,
        "ProjectRepoListResponse": {
            "type": "object",
            "required": ["counts", "submissions"],
            "properties": {
                "counts": {
                    "type": "object",
                    "properties": {status: {"type": "integer"} for status in statuses},
                },
                "submissions": {
                    "type": "array",
                    "items": {"$ref": "#/components/schemas/ProjectRepoResponse"},
                },
            },
        },
        "ProjectRepoUpdateRequest": {
            "type": "object",
            "additionalProperties": False,
            "required": ["repo_status"],
            "properties": {"repo_status": {"type": "string", "enum": statuses}},
        },
    }


def document_path(runtime_route: str) -> str:
    """Return the path relative to the document's declared admin API server."""

    if not runtime_route.startswith(f"{ADMIN_API_PREFIX}/"):
        raise ValueError("management route is outside the admin API server")
    return runtime_route.removeprefix(ADMIN_API_PREFIX)


def _error_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["error"],
        "properties": {
            "error": {
                "type": "object",
                "additionalProperties": False,
                "required": ["code", "message", "request_id"],
                "properties": {
                    "code": {"type": "string"},
                    "message": {"type": "string"},
                    "request_id": {"type": "string"},
                    "fields": {
                        "type": "object",
                        "additionalProperties": {
                            "type": "array",
                            "items": {"type": "string"},
                        },
                    },
                },
            },
            "result": {
                "oneOf": [
                    {"$ref": "#/components/schemas/CredentialMetadata"},
                    {"$ref": "#/components/schemas/SiteSettingRevisionConflict"},
                    {"$ref": "#/components/schemas/SiteNavigationRevisionConflict"},
                    {"$ref": "#/components/schemas/SponsorRevisionConflict"},
                ]
            },
        },
    }


def _credential_schema(*, include_token: bool = False) -> dict[str, Any]:
    required = [
        "credential_id",
        "name",
        "principal_id",
        "principal_label",
        "prefix",
        "scopes",
        "expires_at",
        "state",
        "last_used_at",
        "created_at",
        "revision",
    ]
    properties: dict[str, Any] = {
        "credential_id": {"type": "string", "format": "uuid"},
        "name": {"type": "string", "maxLength": 120},
        "principal_id": {"type": "string", "format": "uuid"},
        "principal_label": {"type": "string", "maxLength": 120},
        "prefix": {"type": "string", "minLength": 16, "maxLength": 16},
        "scopes": {
            "type": "array",
            "minItems": 1,
            "maxItems": 64,
            "items": {"type": "string"},
        },
        "expires_at": {"type": "string", "format": "date-time"},
        "state": {
            "type": "string",
            "enum": ["active", "expired", "revoked", "rotated"],
        },
        "last_used_at": {"type": ["string", "null"], "format": "date-time"},
        "created_at": {"type": "string", "format": "date-time"},
        "revision": {"type": "integer", "minimum": 1},
    }
    if include_token:
        required.append("token")
        properties["token"] = {
            "type": "string",
            "description": "One-time response value; never recoverable.",
        }
    return {
        "type": "object",
        "additionalProperties": False,
        "required": required,
        "properties": properties,
    }


def _site_setting_schema(*, include_changed: bool = False) -> dict[str, Any]:
    required = [
        "key",
        "group",
        "label",
        "description",
        "value_type",
        "default",
        "validation",
        "docs_reference",
        "lifecycle",
        "cache_policy",
        "sensitivity",
        "value",
        "source",
        "definition_version",
        "revision",
    ]
    properties: dict[str, Any] = {
        "key": {
            "type": "string",
            "enum": ["site.announcement.enabled", "site.announcement.message"],
        },
        "group": {"type": "string", "const": "site.announcement"},
        "label": {"type": "string", "minLength": 1},
        "description": {"type": "string", "minLength": 1},
        "value_type": {"type": "string", "enum": ["boolean", "string"]},
        "default": {"type": ["boolean", "string"]},
        "validation": {"type": "object"},
        "docs_reference": {"type": "string", "pattern": "^_docs/"},
        "lifecycle": {"type": "string", "const": "active"},
        "cache_policy": {"type": "string", "const": "uncached"},
        "sensitivity": {"type": "string", "const": "public"},
        "value": {"type": ["boolean", "string"]},
        "source": {"type": "string", "enum": ["code_default", "studio", "admin_api"]},
        "definition_version": {"type": "integer", "minimum": 1},
        "revision": {"type": "integer", "minimum": 0},
    }
    if include_changed:
        required.append("changed")
        properties["changed"] = {"type": "boolean"}
    return {
        "type": "object",
        "additionalProperties": False,
        "required": required,
        "properties": properties,
        "oneOf": [
            {
                "properties": {
                    "key": {"const": "site.announcement.enabled"},
                    "value_type": {"const": "boolean"},
                    "default": {"type": "boolean"},
                    "value": {"type": "boolean"},
                    "validation": {
                        "type": "object",
                        "maxProperties": 0,
                    },
                }
            },
            {
                "properties": {
                    "key": {"const": "site.announcement.message"},
                    "value_type": {"const": "string"},
                    "default": {"type": "string", "maxLength": 500},
                    "value": {"type": "string", "maxLength": 500},
                    "validation": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["max_length", "single_line", "trim", "markup"],
                        "properties": {
                            "max_length": {"const": 500},
                            "single_line": {"const": True},
                            "trim": {"const": True},
                            "markup": {"const": False},
                        },
                    },
                }
            },
        ],
    }


def _site_setting_update_schemas() -> list[dict[str, Any]]:
    common = {
        "expected_revision": {"type": "integer", "minimum": 0},
    }
    return [
        {
            "type": "object",
            "additionalProperties": False,
            "required": ["key", "value", "expected_revision"],
            "properties": {
                "key": {"type": "string", "const": "site.announcement.enabled"},
                "value": {"type": "boolean"},
                **common,
            },
        },
        {
            "type": "object",
            "additionalProperties": False,
            "required": ["key", "value", "expected_revision"],
            "properties": {
                "key": {"type": "string", "const": "site.announcement.message"},
                "value": {
                    "type": "string",
                    "maxLength": 500,
                    "description": (
                        "One public-safe line; the server trims Unicode whitespace and rejects "
                        "markup and control characters."
                    ),
                },
                **common,
            },
        },
    ]


_OPERATIONAL_VALUE_TYPES = ["boolean", "integer", "string"]
_OPERATIONAL_JSON_TYPES = ["boolean", "integer", "string"]


def _operational_setting_schema(*, include_changed: bool = False) -> dict[str, Any]:
    """One operational setting, generated from the registry it documents.

    The enums come from the registry rather than a hand-kept list, so a setting
    added without a schema entry is impossible: the document simply grows the
    key, and ``--check`` fails until the checked-in document is regenerated.
    """

    required = [
        "key",
        "group",
        "label",
        "description",
        "value_type",
        "default",
        "validation",
        "docs_reference",
        "lifecycle",
        "cache_policy",
        "sensitivity",
        "value",
        "source",
        "definition_version",
        "revision",
        "effective_value",
        "effective_layer",
        "env_var",
        "settings_attr",
    ]
    groups = sorted(
        {
            definition.group
            for definition in registered_operational_settings()
            if definition.key in OPERATIONAL_SETTING_KEYS
        }
    )
    properties: dict[str, Any] = {
        "key": {"type": "string", "enum": list(OPERATIONAL_SETTING_KEYS)},
        "group": {"type": "string", "enum": groups},
        "label": {"type": "string", "minLength": 1},
        "description": {"type": "string", "minLength": 1},
        "value_type": {"type": "string", "enum": _OPERATIONAL_VALUE_TYPES},
        "default": {"type": _OPERATIONAL_JSON_TYPES},
        "validation": {"type": "object"},
        "docs_reference": {"type": "string", "pattern": "^_docs/"},
        "lifecycle": {"type": "string", "const": "active"},
        "cache_policy": {"type": "string", "const": "stamped"},
        "sensitivity": {"type": "string", "const": "operational"},
        "value": {"type": _OPERATIONAL_JSON_TYPES},
        "source": {"type": "string", "enum": ["code_default", "studio", "admin_api"]},
        "definition_version": {"type": "integer", "minimum": 1},
        "revision": {"type": "integer", "minimum": 0},
        "effective_value": {
            "type": _OPERATIONAL_JSON_TYPES,
            "description": (
                "The value the running processes resolve today, which is the stored row "
                "only when one exists."
            ),
        },
        "effective_layer": {
            "type": "string",
            "enum": ["database", "environment", "settings", "code_default"],
        },
        "env_var": {
            "type": "string",
            "description": "Environment variable consulted when no row is stored; may be empty.",
        },
        "settings_attr": {
            "type": "string",
            "description": "Settings attribute consulted after the environment; may be empty.",
        },
    }
    if include_changed:
        required.append("changed")
        properties["changed"] = {"type": "boolean"}
    return {
        "type": "object",
        "additionalProperties": False,
        "required": required,
        "properties": properties,
    }


def _operational_setting_result_schema() -> dict[str, Any]:
    """A batch result item: the stored projection, without the runtime fields."""

    schema = _operational_setting_schema(include_changed=True)
    for field in ("effective_value", "effective_layer", "env_var", "settings_attr"):
        schema["required"].remove(field)
        del schema["properties"][field]
    return schema


def _operational_setting_update_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["key", "value", "expected_revision"],
        "properties": {
            "key": {"type": "string", "enum": list(OPERATIONAL_SETTING_KEYS)},
            "value": {"type": _OPERATIONAL_JSON_TYPES},
            "expected_revision": {"type": "integer", "minimum": 0},
        },
    }


def _oauth_provider_schema() -> dict[str, Any]:
    """One OAuth provider.  There is no secret field: the secret is write-only."""

    return {
        "type": "object",
        "additionalProperties": False,
        "required": [
            "provider",
            "name",
            "label",
            "configure_url",
            "callback_path",
            "callback_url",
            "scopes",
            "client_id",
            "has_secret",
            "is_configured",
            "is_enabled",
        ],
        "properties": {
            "provider": {"type": "string", "enum": list(SUPPORTED_PROVIDERS)},
            "name": {"type": "string", "minLength": 1},
            "label": {"type": "string", "minLength": 1},
            "configure_url": {"type": "string", "minLength": 1},
            "callback_path": {"type": "string", "pattern": "^/"},
            "callback_url": {"type": "string", "minLength": 1},
            "scopes": {"type": "array", "items": {"type": "string"}},
            "client_id": {"type": "string", "maxLength": 191},
            "has_secret": {
                "type": "boolean",
                "description": (
                    "Whether a client secret is stored. The secret itself is never returned."
                ),
            },
            "is_configured": {"type": "boolean"},
            "is_enabled": {"type": "boolean"},
        },
    }


def _privacy_erasure_schemas() -> dict[str, Any]:
    email = {"type": "string", "format": "email", "maxLength": 254}
    token = {"type": "string", "minLength": 1, "maxLength": 256}
    counts = {"type": "object", "additionalProperties": {"type": "integer", "minimum": 1}}
    scope = {"const": "website_database"}
    return {
        "PrivacyErasureDelivery": {
            "type": "object",
            "required": ["case_id", "operation"],
            "additionalProperties": False,
            "properties": {
                "case_id": {"type": "string", "format": "uuid"},
                "operation": {"enum": ["store", "status", "expire"]},
                "token_digest": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
                "expires_at": {"type": "string", "format": "date-time"},
                "sealed_file": {"type": "string", "contentEncoding": "base64"},
                "offset": {"type": "integer", "minimum": 0},
                "sealed_size": {"type": "integer", "minimum": 1},
                "file_digest": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
            },
        },
        "PrivacyErasureDeliveryRecord": {
            "type": "object",
            "required": ["expires_at"],
            "properties": {
                "expires_at": {"type": "string", "format": "date-time"},
                "file_digest": {"type": "string"},
                "ready": {"type": "boolean"},
                "deleted_at": {"type": ["string", "null"], "format": "date-time"},
                "restore_requested_at": {"type": ["string", "null"], "format": "date-time"},
                "downloads": {"type": "array", "items": {"type": "string", "format": "date-time"}},
            },
        },
        "PrivacyErasureInspect": {
            "type": "object",
            "additionalProperties": False,
            "required": ["email", "mode"],
            "properties": {"email": email, "mode": {"enum": ["preview", "verify"]}},
        },
        "PrivacyErasureExport": {
            "type": "object",
            "additionalProperties": False,
            "required": ["email"],
            "properties": {"email": email},
        },
        "PrivacyRecipientExport": {
            "type": "object",
            "additionalProperties": False,
            "required": [
                "scope",
                "counts",
                "records",
                "exclusions",
                "unsupported_sources",
                "redactions",
                "export_token",
            ],
            "properties": {
                "scope": scope,
                "counts": counts,
                "records": {
                    "type": "object",
                    "description": "Approved fields per source label.",
                    "additionalProperties": {"type": "array", "items": {"type": "object"}},
                },
                "exclusions": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "required": ["source", "count", "reason"],
                        "properties": {
                            "source": {"type": "string"},
                            "count": {"type": "integer", "minimum": 1},
                            "reason": {"type": "string"},
                        },
                    },
                },
                "unsupported_sources": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "required": ["source", "reason"],
                        "properties": {"source": {"type": "string"}, "reason": {"type": "string"}},
                    },
                },
                "redactions": {"type": "object"},
                "export_token": {"type": "string", "minLength": 1, "maxLength": 1024},
            },
        },
        "PrivacyErasureApply": {
            "type": "object",
            "additionalProperties": False,
            "required": ["email", "preview_token", "export_token", "confirmed"],
            "properties": {
                "email": email,
                "preview_token": token,
                "export_token": {"type": "string", "minLength": 1, "maxLength": 1024},
                "confirmed": {"const": True},
                "certificates_handled": {"type": "boolean", "default": False},
            },
        },
        "PrivacyErasureInspection": {
            "type": "object",
            "additionalProperties": False,
            "required": ["scope", "counts"],
            "oneOf": [
                {"required": ["preview_token", "certificate_references"]},
                {"required": ["verified"]},
            ],
            "properties": {
                "scope": scope,
                "counts": counts,
                "preview_token": token,
                "certificate_references": {"type": "integer", "minimum": 0},
                "verified": {"type": "boolean"},
            },
        },
        "PrivacyErasureResult": {
            "type": "object",
            "additionalProperties": False,
            "required": ["scope", "deleted_counts", "replayed"],
            "properties": {
                "scope": scope,
                "deleted_counts": counts,
                "replayed": {"type": "boolean"},
            },
        },
    }


def _event_launch_schemas() -> dict[str, Any]:
    url = {"type": "string", "format": "uri"}
    nullable_url = {"anyOf": [url, {"type": "null"}]}
    uuid = {"type": "string", "format": "uuid"}
    count = {"type": "integer", "minimum": 0}
    return {
        "EventAdminDetail": {
            "type": "object",
            "required": ["event"],
            "properties": {"event": {"type": "object"}},
        },
        "EventAdminRead": {
            "oneOf": [
                {"$ref": "#/components/schemas/EventAdminDetail"},
                {
                    "type": "object",
                    "required": ["launch"],
                    "properties": {"launch": {"$ref": "#/components/schemas/EventLaunchStatus"}},
                },
            ]
        },
        "EventLaunchStatus": {
            "type": "object",
            "properties": {
                "event": {
                    "type": "object",
                    "properties": {
                        "id": uuid,
                        "public_id": {"type": ["integer", "null"]},
                        "slug": {"type": "string"},
                        "start_datetime": {"type": "string", "format": "date-time"},
                    },
                },
                "if_match": {"type": "string", "description": "Pass as If-Match to launch."},
                "launch_available": {"type": "boolean"},
                "join_url": nullable_url,
                "prepared_url": nullable_url,
                "job": {
                    "type": ["object", "null"],
                    "properties": {
                        "id": uuid,
                        "status": {"type": "string"},
                        "attempts": count,
                        "last_error_code": {"type": ["string", "null"]},
                        "matches_current_join": {"type": "boolean"},
                        "relay_accepted": count,
                        "delivery_failed": count,
                        "delivery_states": {"type": "object", "additionalProperties": count},
                    },
                },
            },
        },
        "EventLaunchRequest": {
            "type": "object",
            "required": ["confirmed"],
            "additionalProperties": False,
            "properties": {
                "confirmed": {"const": True},
                "youtube_url": {**url, "description": "Optional override of the prepared video."},
            },
        },
        "EventLaunchResult": {
            "type": "object",
            "required": ["event_id", "join_url", "job_id", "enqueued", "replayed"],
            "properties": {
                "event_id": uuid,
                "join_url": url,
                "job_id": uuid,
                "enqueued": {"type": "boolean"},
                "replayed": {"type": "boolean"},
            },
        },
    }


def generate_document() -> dict[str, Any]:
    paths: dict[str, Any] = {}
    for capability in CAPABILITY_REGISTRY:
        adapter = capability.admin_api
        if adapter.test_only:
            continue
        operation: dict[str, Any] = {
            "operationId": adapter.operation_id,
            "summary": capability.description,
            "security": [{"BearerAuth": list(adapter.scopes)}],
            "x-capability-key": capability.key,
            "x-django-permission": capability.django_permission,
            "x-audit-action": capability.audit_action,
            "x-concurrency": capability.concurrency.value,
            "x-idempotency": capability.idempotency.value,
            "x-rate-class": adapter.rate_class,
            "x-rate-cost": adapter.rate_cost,
            "responses": {
                str(adapter.success_status): {
                    "description": "Success",
                    "content": {
                        "application/json": {
                            "schema": {"$ref": f"#/components/schemas/{adapter.result_schema}"}
                        }
                    },
                },
                **{
                    str(status): {
                        "description": "Safe management API error",
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/APIError"}
                            }
                        },
                    }
                    for status in (400, 401, 403, 404, 405, 409, 413, 415, 428, 429, 500)
                },
            },
        }
        parameters: list[dict[str, Any]] = []
        if capability.idempotency is IdempotencyPolicy.REQUIRED:
            parameters.append(
                {
                    "name": "Idempotency-Key",
                    "in": "header",
                    "required": True,
                    "schema": {"type": "string", "minLength": 1, "maxLength": 512},
                }
            )
        if capability.concurrency is ConcurrencyPolicy.IF_MATCH:
            if_match_pattern = (
                '^"rev-[0-9]+"$'
                if capability.key == "site.navigation.write"
                else '^"rev-[1-9][0-9]*"$'
            )
            parameters.append(
                {
                    "name": "If-Match",
                    "in": "header",
                    "required": True,
                    "schema": {"type": "string", "pattern": if_match_pattern},
                }
            )
        parameters = launch_parameters(capability.key, parameters)
        parameters = slack_parameters(capability.key, parameters)
        if capability.key == "events.manage.list":
            parameters.extend(_event_list_parameters())
        if capability.key == "events.manage.detail":
            parameters.append(
                {
                    "name": "view",
                    "in": "query",
                    "description": "Return only the current event launch and batch status.",
                    "schema": {"type": "string", "enum": ["launch"]},
                }
            )
        if capability.key == "events.launch.send":
            parameters.append(
                {
                    "name": "event_id",
                    "in": "path",
                    "required": True,
                    "schema": {"type": "string", "format": "uuid"},
                }
            )
        if capability.key == "academy.report":
            parameters.extend(
                {
                    "name": name,
                    "in": "query",
                    "required": False,
                    "description": f"UTC day {name} (YYYY-MM-DD), inclusive.",
                    "schema": {"type": "string", "format": "date"},
                }
                for name in ("from", "to")
            )
        if capability.key == "courses.registrations.totals":
            parameters.append(
                {
                    "name": "family",
                    "in": "query",
                    "required": False,
                    "description": "Only cohorts of this course family slug.",
                    "schema": {"type": "string"},
                }
            )
        if capability.key == "events.registrations.totals":
            parameters.extend(
                [
                    {
                        "name": "top",
                        "in": "query",
                        "required": False,
                        "description": "Return only the top N events by site count.",
                        "schema": {"type": "integer", "minimum": 1, "maximum": 1000},
                    },
                    {
                        "name": "published_only",
                        "in": "query",
                        "required": False,
                        "description": "Only published events.",
                        "schema": {"type": "string", "enum": ["true", "false", "1", "0"]},
                    },
                ]
            )
        parameters.extend(_PROJECT_ENRICHMENT_PARAMETERS.get(capability.key, []))
        if capability.key == "events.manage.speakers.update":
            parameters.append(
                {"name": "short", "in": "path", "required": True, "schema": {"type": "string"}}
            )
        if parameters:
            operation["parameters"] = parameters
        if adapter.request_schema:
            operation["requestBody"] = {
                "required": True,
                "content": {
                    "application/json": {
                        "schema": {"$ref": f"#/components/schemas/{adapter.request_schema}"}
                    }
                },
            }
        paths.setdefault(document_path(adapter.route), {})[adapter.method.casefold()] = operation
    return {
        "openapi": "3.1.0",
        "info": {
            "title": "DataTalks.Club management API",
            "version": settings.VERSION,
        },
        "servers": [{"url": "/api/v1/admin"}],
        "paths": paths,
        "components": {
            "securitySchemes": {
                "BearerAuth": {
                    "type": "http",
                    "scheme": "bearer",
                    "description": "Strict dtca_v1 management credential",
                }
            },
            "schemas": {
                **slack_schemas(),
                **_resource_page_schemas(),
                **_project_repo_schemas(),
                **_privacy_erasure_schemas(),
                **_event_launch_schemas(),
                "EventSpeakerTitleUpdate": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["title"],
                    "properties": {
                        "title": {
                            "type": "string",
                            "description": (
                                "Plain text, 1–80 characters after trimming. "
                                "Control characters, angle brackets and Cyrillic are disallowed."
                            ),
                            "minLength": 1,
                        },
                    },
                },
                "EventSpeakerDetail": {
                    "type": "object",
                    "required": ["speaker"],
                    "additionalProperties": False,
                    "properties": {
                        "speaker": {
                            "type": "object",
                            "additionalProperties": False,
                            "required": ["id", "short", "name", "kind", "title", "public_path"],
                            "properties": {
                                "id": {"type": "integer"},
                                "short": {"type": "string"},
                                "name": {"type": "string"},
                                "kind": {"type": "string"},
                                "title": {"type": "string"},
                                "public_path": {"type": "string"},
                            },
                        },
                    },
                },
                "AdminHealth": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["status", "version", "source_sha", "image_digest"],
                    "properties": {
                        "status": {"type": "string", "const": "ok"},
                        "version": {"type": "string"},
                        "source_sha": {"type": ["string", "null"]},
                        "image_digest": {"type": ["string", "null"]},
                    },
                },
                "SiteSetting": _site_setting_schema(),
                "SiteSettingResult": _site_setting_schema(include_changed=True),
                "SiteSettings": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["settings"],
                    "properties": {
                        "settings": {
                            "type": "array",
                            "minItems": 2,
                            "maxItems": 2,
                            "items": {"$ref": "#/components/schemas/SiteSetting"},
                        }
                    },
                },
                "SiteSettingsBatchRequest": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["updates"],
                    "properties": {
                        "updates": {
                            "type": "array",
                            "minItems": 1,
                            "maxItems": 2,
                            "items": {"oneOf": _site_setting_update_schemas()},
                        }
                    },
                },
                "SiteSettingsBatchResult": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["settings", "replayed"],
                    "properties": {
                        "settings": {
                            "type": "array",
                            "minItems": 1,
                            "maxItems": 2,
                            "items": {"$ref": "#/components/schemas/SiteSettingResult"},
                        },
                        "replayed": {"type": "boolean"},
                    },
                },
                "SiteSettingRevisionConflict": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["key", "revision"],
                    "properties": {
                        "key": {
                            "type": "string",
                            "enum": [
                                "site.announcement.enabled",
                                "site.announcement.message",
                            ],
                        },
                        "revision": {"type": "integer", "minimum": 0},
                    },
                },
                "OperationalSetting": _operational_setting_schema(),
                "OperationalSettingResult": _operational_setting_result_schema(),
                "OperationalSettings": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["settings"],
                    "properties": {
                        "settings": {
                            "type": "array",
                            "minItems": len(OPERATIONAL_SETTING_KEYS),
                            "maxItems": len(OPERATIONAL_SETTING_KEYS),
                            "items": {"$ref": "#/components/schemas/OperationalSetting"},
                        }
                    },
                },
                "OperationalSettingsBatchRequest": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["updates"],
                    "properties": {
                        "updates": {
                            "type": "array",
                            "minItems": 1,
                            "maxItems": len(OPERATIONAL_SETTING_KEYS),
                            "items": _operational_setting_update_schema(),
                        }
                    },
                },
                "OperationalSettingsBatchResult": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["settings", "replayed"],
                    "properties": {
                        "settings": {
                            "type": "array",
                            "minItems": 1,
                            "maxItems": len(OPERATIONAL_SETTING_KEYS),
                            "items": {"$ref": "#/components/schemas/OperationalSettingResult"},
                        },
                        "replayed": {"type": "boolean"},
                    },
                },
                "OAuthProvider": _oauth_provider_schema(),
                "OAuthProviders": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["providers"],
                    "properties": {
                        "providers": {
                            "type": "array",
                            "minItems": len(SUPPORTED_PROVIDERS),
                            "maxItems": len(SUPPORTED_PROVIDERS),
                            "items": {"$ref": "#/components/schemas/OAuthProvider"},
                        }
                    },
                },
                "OAuthProviderUpdate": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["client_id"],
                    "properties": {
                        "client_id": {"type": "string", "maxLength": 191},
                        "secret": {
                            "type": "string",
                            "maxLength": 191,
                            "writeOnly": True,
                            "description": (
                                "Write-only. Omit to leave the stored secret unchanged; send an "
                                "empty string to clear it. It is never returned by any read."
                            ),
                        },
                    },
                },
                "CredentialMetadata": _credential_schema(),
                "CredentialSecret": _credential_schema(include_token=True),
                "CredentialList": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["items", "page", "page_size", "total_count"],
                    "properties": {
                        "items": {
                            "type": "array",
                            "items": {"$ref": "#/components/schemas/CredentialMetadata"},
                        },
                        "page": {"type": "integer", "minimum": 1},
                        "page_size": {"type": "integer", "minimum": 1, "maximum": 100},
                        "total_count": {"type": "integer", "minimum": 0},
                    },
                },
                "CredentialCreateRequest": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": [
                        "target_principal_id",
                        "name",
                        "scopes",
                        "confirmed",
                    ],
                    "properties": {
                        "target_principal_id": {"type": "string", "format": "uuid"},
                        "name": {"type": "string", "minLength": 1, "maxLength": 120},
                        "scopes": {
                            "type": "array",
                            "minItems": 1,
                            "maxItems": 64,
                            "uniqueItems": True,
                            "items": {"type": "string"},
                        },
                        "expires_at": {"type": "string", "format": "date-time"},
                        "confirmed": {"type": "boolean", "const": True},
                    },
                },
                "CredentialRotateRequest": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["confirmed"],
                    "properties": {
                        "expires_at": {"type": "string", "format": "date-time"},
                        "overlap_seconds": {
                            "type": "integer",
                            "minimum": 0,
                            "maximum": 3600,
                            "default": 0,
                        },
                        "confirmed": {"type": "boolean", "const": True},
                    },
                },
                "CredentialRevokeRequest": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["confirmed"],
                    "properties": {
                        "confirmed": {"type": "boolean", "const": True},
                    },
                },
                "EventIdentity": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": [
                        "id",
                        "public_id",
                        "public_url",
                        "title",
                        "slug",
                        "canonical_path",
                        "registration_path",
                        "provenance",
                    ],
                    "properties": {
                        "id": {"type": "string", "format": "uuid"},
                        "public_id": {"type": "integer", "minimum": 1, "readOnly": True},
                        "public_url": {"type": "string", "format": "uri", "readOnly": True},
                        "title": {"type": "string", "minLength": 1},
                        "slug": {"type": "string", "minLength": 1},
                        "canonical_path": {
                            "type": "string",
                            "pattern": "^/events/[1-9][0-9]*/[-a-z0-9]+$",
                            "readOnly": True,
                        },
                        "registration_path": {
                            "type": "string",
                            "pattern": "^/events/[1-9][0-9]*/[-a-z0-9]+/register$",
                            "readOnly": True,
                        },
                        "provenance": {
                            "type": "object",
                            "additionalProperties": False,
                            "required": [
                                "repository",
                                "revision",
                                "source_key",
                                "source_path",
                                "source_checksum",
                            ],
                            "properties": {
                                "repository": {"type": "string"},
                                "revision": {"type": "string"},
                                "source_key": {"type": "string"},
                                "source_path": {"type": "string"},
                                "source_checksum": {
                                    "type": "string",
                                    "pattern": "^[0-9a-f]{64}$",
                                },
                            },
                        },
                    },
                },
                "EventIdentityList": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["items", "page", "page_size", "total_count"],
                    "properties": {
                        "items": {
                            "type": "array",
                            "items": {"$ref": "#/components/schemas/EventIdentity"},
                        },
                        "page": {"type": "integer", "minimum": 1},
                        "page_size": {"type": "integer", "minimum": 1, "maximum": 100},
                        "total_count": {"type": "integer", "minimum": 0},
                    },
                },
                "SiteNavigationEntry": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["key", "label", "target", "position", "visible"],
                    "properties": {
                        "key": {
                            "type": "string",
                            "pattern": "^[a-z][a-z0-9_]{0,31}$",
                        },
                        "label": {"type": "string", "minLength": 1, "maxLength": 80},
                        "target": {
                            "type": "string",
                            "enum": [
                                "home",
                                "events",
                                "course_list",
                                "articles",
                                "podcast",
                                "wiki-home",
                                "books",
                                "docs-home",
                                "faq-home",
                                "slack",
                            ],
                        },
                        "position": {"type": "integer", "minimum": 1, "maximum": 12},
                        "visible": {"type": "boolean"},
                    },
                },
                "SiteNavigation": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["menu", "source", "revision", "entries"],
                    "properties": {
                        "menu": {"type": "string", "const": "primary"},
                        "source": {
                            "type": "string",
                            "enum": ["code_default", "studio", "admin_api"],
                        },
                        "revision": {"type": "integer", "minimum": 0},
                        "entries": {
                            "type": "array",
                            "minItems": 1,
                            "maxItems": 12,
                            "items": {"$ref": "#/components/schemas/SiteNavigationEntry"},
                        },
                    },
                },
                "SiteNavigationReplaceRequest": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["entries"],
                    "properties": {
                        "entries": {
                            "type": "array",
                            "minItems": 1,
                            "maxItems": 12,
                            "items": {"$ref": "#/components/schemas/SiteNavigationEntry"},
                        }
                    },
                },
                "SiteNavigationCommandResult": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": [
                        "menu",
                        "source",
                        "revision",
                        "entries",
                        "changed",
                        "replayed",
                    ],
                    "properties": {
                        "menu": {"type": "string", "const": "primary"},
                        "source": {
                            "type": "string",
                            "enum": ["code_default", "studio", "admin_api"],
                        },
                        "revision": {"type": "integer", "minimum": 0},
                        "entries": {
                            "type": "array",
                            "minItems": 1,
                            "maxItems": 12,
                            "items": {"$ref": "#/components/schemas/SiteNavigationEntry"},
                        },
                        "changed": {"type": "boolean"},
                        "replayed": {"type": "boolean"},
                    },
                },
                "SiteNavigationRevisionConflict": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["menu", "revision"],
                    "properties": {
                        "menu": {"type": "string", "const": "primary"},
                        "revision": {"type": "integer", "minimum": 0},
                    },
                },
                "SponsorAssignment": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["placement", "position", "enabled"],
                    "properties": {
                        "placement": {"type": "string", "enum": ["events_hub", "public_directory"]},
                        "position": {"type": "integer", "minimum": 1},
                        "enabled": {"type": "boolean"},
                    },
                },
                "Sponsor": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": [
                        "id",
                        "key",
                        "name",
                        "url",
                        "tagline",
                        "lifecycle",
                        "source",
                        "revision",
                        "assignments",
                        "created_at",
                        "updated_at",
                    ],
                    "properties": {
                        "id": {"type": "string", "format": "uuid"},
                        "key": {
                            "type": "string",
                            "pattern": "^[a-z0-9][a-z0-9-]{0,63}$",
                        },
                        "name": {"type": "string", "minLength": 1, "maxLength": 120},
                        "url": {"type": "string", "maxLength": 500},
                        "tagline": {"type": "string", "maxLength": 200},
                        "lifecycle": {
                            "type": "string",
                            "enum": ["draft", "active", "archived"],
                        },
                        "source": {"type": "string", "enum": ["studio", "admin_api", "import"]},
                        "revision": {"type": "integer", "minimum": 1},
                        "assignments": {
                            "type": "array",
                            "maxItems": 1,
                            "items": {"$ref": "#/components/schemas/SponsorAssignment"},
                        },
                        "created_at": {"type": "string", "format": "date-time"},
                        "updated_at": {"type": "string", "format": "date-time"},
                    },
                },
                "SponsorList": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["items", "page", "page_size", "total_count"],
                    "properties": {
                        "items": {
                            "type": "array",
                            "items": {"$ref": "#/components/schemas/Sponsor"},
                        },
                        "page": {"type": "integer", "minimum": 1},
                        "page_size": {"type": "integer", "minimum": 1, "maximum": 100},
                        "total_count": {"type": "integer", "minimum": 0},
                    },
                },
                "SponsorCommandResult": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["sponsor", "replayed"],
                    "properties": {
                        "sponsor": {"$ref": "#/components/schemas/Sponsor"},
                        "replayed": {"type": "boolean"},
                    },
                },
                "SponsorCreateRequest": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["key", "name", "lifecycle", "assignments"],
                    "properties": {
                        "key": {
                            "type": "string",
                            "pattern": "^[a-z0-9][a-z0-9-]{0,63}$",
                        },
                        "name": {"type": "string", "minLength": 1, "maxLength": 120},
                        "url": {"type": "string", "maxLength": 500},
                        "tagline": {"type": "string", "maxLength": 200},
                        "lifecycle": {"type": "string", "enum": ["draft", "active"]},
                        "assignments": {
                            "type": "array",
                            "maxItems": 1,
                            "items": {"$ref": "#/components/schemas/SponsorAssignment"},
                        },
                    },
                },
                "SponsorUpdateRequest": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["name", "lifecycle", "assignments"],
                    "properties": {
                        "name": {"type": "string", "minLength": 1, "maxLength": 120},
                        "url": {"type": "string", "maxLength": 500},
                        "tagline": {"type": "string", "maxLength": 200},
                        "lifecycle": {"type": "string", "enum": ["draft", "active"]},
                        "assignments": {
                            "type": "array",
                            "maxItems": 1,
                            "items": {"$ref": "#/components/schemas/SponsorAssignment"},
                        },
                        "expected_revision": {"type": "integer", "minimum": 1},
                    },
                },
                "SponsorActionRequest": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["confirmed"],
                    "properties": {
                        "confirmed": {"type": "boolean", "const": True},
                        "expected_revision": {"type": "integer", "minimum": 1},
                    },
                },
                "SponsorDirectoryExportRequest": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["confirmed", "reason"],
                    "properties": {
                        "confirmed": {"type": "boolean", "const": True},
                        "reason": {"type": "string", "minLength": 1, "maxLength": 200},
                        "filters": {
                            "type": "object",
                            "additionalProperties": False,
                            "properties": {
                                "lifecycle": {
                                    "type": "string",
                                    "enum": ["draft", "active", "archived"],
                                },
                                "placement": {
                                    "type": "string",
                                    "enum": ["events_hub", "public_directory"],
                                },
                            },
                        },
                        "lifecycle": {
                            "type": "string",
                            "enum": ["draft", "active", "archived"],
                        },
                        "placement": {"type": "string", "enum": ["events_hub", "public_directory"]},
                    },
                },
                "SponsorDirectoryExport": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["filename", "row_count", "csv", "replayed"],
                    "properties": {
                        "filename": {"type": "string", "const": "sponsor-directory.csv"},
                        "row_count": {"type": "integer", "minimum": 0},
                        "csv": {"type": "string"},
                        "replayed": {"type": "boolean"},
                    },
                },
                "SponsorRevisionConflict": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["id", "revision"],
                    "properties": {
                        "id": {"type": "string", "format": "uuid"},
                        "revision": {"type": "integer", "minimum": 1},
                    },
                },
                "LaunchCommand": launch_command_schema(),
                "LaunchResult": {"type": "object"},
                "CertificateCohortListResponse": {
                    "type": "object",
                    "properties": {"items": {"type": "array", "items": {"type": "object"}}},
                },
                "CohortCertificatePreviewRequest": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["name"],
                    "properties": {
                        "name": {"type": "string"},
                        "format": {"type": "string", "enum": ["pdf", "png"]},
                    },
                },
                "CohortCertificatePreviewResponse": {
                    "type": "object",
                    "properties": {
                        "cohort": {"type": "string"},
                        "name": {"type": "string"},
                        "format": {"type": "string"},
                        "date": {"type": "string"},
                        "content_type": {"type": "string"},
                        "filename": {"type": "string"},
                        "content_base64": {"type": "string"},
                    },
                },
                "CohortCertificateIssueRequest": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {
                        "confirm": {
                            "type": "string",
                            "description": "Cohort slug to issue; else a plan only.",
                        },
                        "enrollment_ids": {"type": "array", "items": {"type": "integer"}},
                        "reissue_date": {
                            "type": "string",
                            "format": "date",
                            "description": "Original date. Keeps the selected certificate URLs.",
                        },
                    },
                },
                "CohortCertificateIssueResponse": {
                    "type": "object",
                    "properties": {
                        "cohort": {"type": "string"},
                        "date": {"type": "string"},
                        "graduate_count": {"type": "integer"},
                        "missing_count": {"type": "integer"},
                        "graduates": {"type": "array", "items": {"type": "object"}},
                        "executed": {"type": "boolean"},
                        "issued": {"type": "array", "items": {"type": "object"}},
                        "queued": {
                            "type": "integer",
                            "description": "Certificates left to the background queue.",
                        },
                        "skipped": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "required": ["enrollment_id", "reason"],
                                "properties": {
                                    "enrollment_id": {"type": "integer"},
                                    "reason": {"type": "string"},
                                },
                            },
                        },
                    },
                },
                "CourseCertificateTemplateRequest": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {
                        "banner_template": {"type": "string"},
                        "banner_size": {"type": "string"},
                        "url_base": {"type": "string"},
                        "s3_bucket": {"type": "string"},
                        "cloudfront_distribution_id": {"type": "string"},
                        "date_timezone": {"type": "string"},
                        "instructor_name": {"type": "string"},
                        "instructor_title": {"type": "string"},
                        "signature_image": {
                            "type": "string",
                            "description": "PNG or SVG data URI. Signer fields need a cohort slug.",
                        },
                    },
                },
                "CourseCertificateTemplateResponse": {
                    "type": "object",
                    "required": ["course", "course_title", "banner_template", "banner_size"],
                    "properties": {
                        "course": {"type": "string"},
                        "course_title": {"type": "string"},
                        "banner_template": {"type": "string"},
                        "banner_size": {"type": "string"},
                        "url_base": {"type": "string"},
                        "s3_bucket": {"type": "string"},
                        "cloudfront_distribution_id": {"type": "string"},
                        "date_timezone": {"type": "string"},
                        "cohort": {"type": ["object", "null"]},
                        "last_project_deadline": {"type": ["string", "null"]},
                    },
                },
                "CourseSponsorsResponse": {
                    "type": "object",
                    "required": ["course", "course_title", "sponsors"],
                    "properties": {
                        "course": {"type": "string"},
                        "course_title": {"type": "string"},
                        "sponsors": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "sponsor": {"type": "string"},
                                    "name": {"type": "string"},
                                    "url": {"type": "string"},
                                    "position": {"type": "integer"},
                                    "note": {"type": "string"},
                                },
                            },
                        },
                        "changed": {"type": "boolean"},
                    },
                },
                "TestimonialSetRequest": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["name"],
                    "properties": {
                        "placement": {"type": "string", "enum": ["homepage", "tour"]},
                        "name": {"type": "string", "minLength": 1},
                        "attribution": {"type": "string"},
                        "quote": {"type": "string"},
                        "source_url": {"type": "string"},
                        "portrait_asset_key": {"type": "string"},
                        "role_before": {"type": "string"},
                        "role_after": {"type": "string"},
                        "elapsed": {"type": "string"},
                        "position": {"type": "integer", "minimum": 0},
                        "published": {"type": "boolean"},
                    },
                },
                "TestimonialSetResponse": {
                    "type": "object",
                    "required": ["testimonial", "created", "changed"],
                    "properties": {
                        "testimonial": {
                            "type": "object",
                            "properties": {
                                "id": {"type": "integer"},
                                "placement": {"type": "string"},
                                "name": {"type": "string"},
                                "attribution": {"type": "string"},
                                "quote": {"type": "string"},
                                "source_url": {"type": "string"},
                                "portrait_asset_key": {"type": "string"},
                                "role_before": {"type": "string"},
                                "role_after": {"type": "string"},
                                "elapsed": {"type": "string"},
                                "position": {"type": "integer"},
                                "published": {"type": "boolean"},
                            },
                        },
                        "created": {"type": "boolean"},
                        "changed": {"type": "boolean"},
                    },
                },
                "CourseSponsorsSetRequest": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["sponsors"],
                    "properties": {
                        "sponsors": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "additionalProperties": False,
                                "required": ["sponsor"],
                                "properties": {
                                    "sponsor": {"type": "string"},
                                    "note": {"type": "string", "maxLength": 200},
                                },
                            },
                        },
                    },
                },
                "CoursePeerReviewsResponse": {
                    "type": "object",
                    "required": ["course_id", "course", "course_title", "projects"],
                    "properties": {
                        "course_id": {"type": "integer"},
                        "course": {"type": "string"},
                        "course_title": {"type": "string"},
                        "projects": {"type": "array", "items": {"type": "object"}},
                    },
                },
                "CoursePeerReviewAssignmentsRequest": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {
                        "cohort": {"type": "string"},
                        "project": {"type": "string"},
                    },
                },
                "CoursePeerReviewAssignmentsResponse": {
                    "type": "object",
                    "required": [
                        "course_id",
                        "course",
                        "batched",
                        "reviews_assigned",
                        "projects",
                    ],
                    "properties": {
                        "course_id": {"type": "integer"},
                        "course": {"type": "string"},
                        "batched": {"type": "integer"},
                        "reviews_assigned": {"type": "integer"},
                        "projects": {"type": "array", "items": {"type": "object"}},
                    },
                },
                "CourseInstructor": {
                    "type": "object",
                    "required": ["name"],
                    "additionalProperties": False,
                    "properties": {
                        "name": {"type": "string"},
                        "url": {"type": "string"},
                    },
                },
                "CourseInstructorsRequest": {
                    "type": "object",
                    "required": ["instructors"],
                    "additionalProperties": False,
                    "properties": {
                        "instructors": {
                            "type": "array",
                            "items": {"$ref": "#/components/schemas/CourseInstructor"},
                        },
                    },
                },
                "CourseInstructorsResponse": {
                    "type": "object",
                    "required": ["course", "course_title", "instructors"],
                    "properties": {
                        "course": {"type": "string"},
                        "course_title": {"type": "string"},
                        "instructors": {
                            "type": "array",
                            "items": {"$ref": "#/components/schemas/CourseInstructor"},
                        },
                    },
                },
                "CourseCatalogResponse": {
                    "type": "object",
                    "required": ["course", "title", "outcome", "description"],
                    "properties": {
                        "course": {"type": "string"},
                        "title": {"type": "string"},
                        "visible": {"type": "boolean"},
                        "outcome": {
                            "type": "string",
                            "description": "One-line summary shown on the /courses card.",
                        },
                        "description": {"type": "string"},
                        "topic": {"type": "string"},
                        "level": {"type": "string"},
                        "duration_weeks": {"type": ["integer", "null"]},
                        "duration_from_cohort_dates": {
                            "type": "boolean",
                            "description": (
                                "The family states its cohort's own span (start date to end "
                                "date) as its length, instead of the length computed from "
                                "its curriculum."
                            ),
                        },
                        "hours_per_week": {"type": "string"},
                        "tools": {"type": "array", "items": {"type": "string"}},
                        "project": {"type": "string"},
                        "fits": {"type": "array", "items": {"type": "string"}},
                        "changed": {"type": "array", "items": {"type": "string"}},
                    },
                },
                "CourseCatalogListResponse": {
                    "type": "object",
                    "required": ["courses"],
                    "properties": {
                        "courses": {
                            "type": "array",
                            "items": {"$ref": "#/components/schemas/CourseCatalogResponse"},
                        },
                    },
                },
                "CourseCatalogUpdateRequest": {
                    "type": "object",
                    "additionalProperties": False,
                    "minProperties": 1,
                    "properties": {
                        "outcome": {"type": "string"},
                        "description": {"type": "string"},
                        "topic": {"type": "string"},
                        "level": {"type": "string"},
                        "duration_weeks": {"type": ["integer", "null"], "minimum": 1},
                        "duration_from_cohort_dates": {"type": "boolean"},
                        "hours_per_week": {"type": "string"},
                        "tools": {"type": "array", "items": {"type": "string"}},
                        "project": {"type": "string"},
                        "fits": {"type": "array", "items": {"type": "string"}},
                    },
                },
                "CohortProjectResponse": {
                    "type": "object",
                    "required": ["course", "cohort", "project", "instructions_url"],
                    "properties": {
                        "course": {"type": "string"},
                        "cohort": {"type": "string"},
                        "project": {"type": "string"},
                        "title": {"type": "string"},
                        "instructions_url": {"type": "string"},
                        "description": {"type": "string"},
                        "changed": {"type": "array", "items": {"type": "string"}},
                    },
                },
                "CohortProjectUpdateRequest": {
                    "type": "object",
                    "additionalProperties": False,
                    "minProperties": 1,
                    "properties": {
                        "instructions_url": {
                            "type": "string",
                            "description": "http(s) URL; an empty string clears it.",
                        },
                        "description": {"type": "string"},
                    },
                },
                "CourseSelfPacedRequest": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {"self_paced_only": {"type": "boolean"}},
                },
                "CourseSelfPacedResponse": {
                    "type": "object",
                    "required": [
                        "course",
                        "course_title",
                        "self_paced_cohort",
                        "campaign",
                        "self_paced_only",
                        "changes",
                    ],
                    "properties": {
                        "course": {"type": "string"},
                        "course_title": {"type": "string"},
                        "self_paced_cohort": {"type": ["object", "null"]},
                        "campaign": {"type": ["object", "null"]},
                        "self_paced_only": {"type": "boolean"},
                        "changes": {"type": "array", "items": {"type": "string"}},
                    },
                },
                "ProjectEnrichmentRow": {
                    "type": ["object", "null"],
                    "properties": {
                        "repo": {"type": "string"},
                        "description": {"type": "string"},
                        "tags": {"type": "array", "items": {"type": "string"}},
                        "source": {"type": "string"},
                        "edited_by": {"type": "string"},
                        "edited_at": {"type": ["string", "null"]},
                        "title": {"type": "string"},
                        "confidence": {"type": "string"},
                        "is_unavailable": {"type": "boolean"},
                        "is_coursework": {"type": "boolean"},
                        "shown_description": {"type": "string"},
                        "updated_at": {"type": ["string", "null"]},
                    },
                },
                "ProjectEnrichmentSubmission": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "integer"},
                        "github_link": {"type": "string"},
                        "course": {"type": "string"},
                        "cohort": {"type": "string"},
                        "cohort_identifier": {"type": "string"},
                        "project": {"type": "string"},
                    },
                },
                "ProjectEnrichmentResponse": {
                    "type": "object",
                    "required": ["repo", "submission", "enrichment", "submissions"],
                    "properties": {
                        "repo": {"type": "string"},
                        "submission": {"type": ["integer", "null"]},
                        "enrichment": {"$ref": "#/components/schemas/ProjectEnrichmentRow"},
                        "submissions": {
                            "type": "array",
                            "items": {"$ref": "#/components/schemas/ProjectEnrichmentSubmission"},
                        },
                    },
                },
                "ProjectEnrichmentRecord": {
                    "type": "object",
                    "additionalProperties": False,
                    "description": (
                        "Name the repository by submission id and/or repo (GitHub URL or "
                        "owner/name); give a description and/or tags."
                    ),
                    "properties": {
                        "submission": {"type": "integer"},
                        "repo": {"type": "string"},
                        "description": {"type": "string", "maxLength": 200},
                        "tags": {
                            "type": "array",
                            "minItems": 1,
                            "maxItems": 6,
                            "items": {
                                "type": "string",
                                "pattern": "^[a-z0-9]+(-[a-z0-9]+)*$",
                                "maxLength": 40,
                            },
                        },
                        "source": {
                            "type": "string",
                            "pattern": "^(manual|agent(-[a-z0-9]+)*)$",
                            "default": "manual",
                        },
                    },
                },
                "ProjectEnrichmentSetRequest": {
                    "allOf": [
                        {"$ref": "#/components/schemas/ProjectEnrichmentRecord"},
                        {
                            "type": "object",
                            "properties": {"dry_run": {"type": "boolean", "default": False}},
                        },
                    ],
                },
                "ProjectEnrichmentSetResponse": {
                    "type": "object",
                    "required": ["repo", "submission", "result", "dry_run", "enrichment"],
                    "properties": {
                        "repo": {"type": "string"},
                        "submission": {"type": ["integer", "null"]},
                        "result": {"type": "string", "enum": ["created", "updated", "unchanged"]},
                        "dry_run": {"type": "boolean"},
                        "enrichment": {"$ref": "#/components/schemas/ProjectEnrichmentRow"},
                    },
                },
                "ProjectEnrichmentImportRequest": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["records"],
                    "properties": {
                        "records": {
                            "type": "array",
                            "minItems": 1,
                            "maxItems": 500,
                            "items": {"$ref": "#/components/schemas/ProjectEnrichmentRecord"},
                        },
                        "dry_run": {"type": "boolean", "default": False},
                    },
                },
                "ProjectEnrichmentImportResponse": {
                    "type": "object",
                    "required": ["dry_run", "applied", "total", "errors", "results"],
                    "properties": {
                        "dry_run": {"type": "boolean"},
                        "applied": {"type": "boolean"},
                        "total": {"type": "integer"},
                        "created": {"type": "integer"},
                        "updated": {"type": "integer"},
                        "unchanged": {"type": "integer"},
                        "errors": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "line": {"type": "integer"},
                                    "code": {"type": "string"},
                                    "message": {"type": "string"},
                                },
                            },
                        },
                        "results": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "repo": {"type": "string"},
                                    "result": {"type": "string"},
                                },
                            },
                        },
                    },
                },
                "ProjectEnrichmentMissingResponse": {
                    "type": "object",
                    "required": ["total", "limit", "offset", "items"],
                    "properties": {
                        "total": {"type": "integer"},
                        "limit": {"type": "integer"},
                        "offset": {"type": "integer"},
                        "items": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "repo": {"type": "string"},
                                    "missing": {"type": "string", "enum": ["row", "description"]},
                                    "submission": {
                                        "$ref": "#/components/schemas/ProjectEnrichmentSubmission"
                                    },
                                },
                            },
                        },
                    },
                },
                "ProjectFacetsResponse": {
                    "type": "object",
                    "required": ["repo", "facets_version", "facets", "rows"],
                    "properties": {
                        "repo": {"type": "string"},
                        "submission": {"type": ["integer", "null"]},
                        "has_enrichment_row": {"type": "boolean"},
                        "scopes": {"type": "array", "items": {"type": "string"}},
                        "facets_version": {"type": "string"},
                        "facets_extracted_at": {"type": ["string", "null"]},
                        "facets": {
                            "type": "object",
                            "additionalProperties": {"type": "array", "items": {"type": "string"}},
                        },
                        "rows": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "key": {"type": "string"},
                                    "value": {"type": "string"},
                                    "confidence": {"type": "string"},
                                    "evidence": {"type": "string"},
                                },
                            },
                        },
                    },
                },
                "ProjectFacetsRecord": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["repo", "schema", "course", "readme_state"],
                    "description": (
                        "A project-facets-v1 worker line, plus the prepare script's "
                        "file_facets and the brief it was read from (used to check "
                        "evidence, never stored)."
                    ),
                    "properties": {
                        "repo": {"type": "string"},
                        "schema": {"type": "string", "const": "project-facets-v1"},
                        "course": {"type": "string"},
                        "readme_state": {"type": "string", "enum": ["full", "thin", "missing"]},
                        "repo_kind": {"type": "string"},
                        "facets": {"type": "object"},
                        "confidence": {"type": "object"},
                        "evidence": {"type": "object"},
                        "unknown": {"type": "array", "items": {"type": "string"}},
                        "file_facets": {"type": "object"},
                        "brief": {"type": "string"},
                        "evidence_checked": {
                            "type": "string",
                            "enum": ["client"],
                            "description": (
                                "The CLI checked evidence verbatim against the local brief; "
                                "send brief_sha256 instead of the brief."
                            ),
                        },
                        "brief_sha256": {"type": "string", "pattern": "^[0-9a-f]{16,64}$"},
                        "dry_run": {"type": "boolean"},
                    },
                },
                "ProjectFacetsSetResponse": {
                    "allOf": [
                        {"$ref": "#/components/schemas/ProjectFacetsResponse"},
                        {
                            "type": "object",
                            "properties": {
                                "result": {"type": "string"},
                                "dry_run": {"type": "boolean"},
                                "warnings": {"type": "array", "items": {"type": "string"}},
                            },
                        },
                    ],
                },
                "ProjectFacetsImportRequest": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["items"],
                    "properties": {
                        "items": {
                            "type": "array",
                            "minItems": 1,
                            "maxItems": 100,
                            "items": {"$ref": "#/components/schemas/ProjectFacetsRecord"},
                        },
                        "dry_run": {"type": "boolean", "default": False},
                    },
                },
                "ProjectFacetsImportResponse": {
                    "type": "object",
                    "required": ["dry_run", "total", "results"],
                    "properties": {
                        "dry_run": {"type": "boolean"},
                        "total": {"type": "integer"},
                        "created": {"type": "integer"},
                        "updated": {"type": "integer"},
                        "unchanged": {"type": "integer"},
                        "rejected": {"type": "integer"},
                        "results": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "line": {"type": "integer"},
                                    "repo": {"type": "string"},
                                    "result": {"type": "string"},
                                    "problems": {"type": "array", "items": {"type": "string"}},
                                    "warnings": {"type": "array", "items": {"type": "string"}},
                                },
                            },
                        },
                    },
                },
                "ProjectFacetsClearRequest": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["repos"],
                    "properties": {
                        "repos": {
                            "type": "array",
                            "minItems": 1,
                            "maxItems": 100,
                            "items": {"type": "string"},
                        },
                        "dry_run": {"type": "boolean", "default": False},
                    },
                },
                "ProjectFacetsClearResponse": {
                    "type": "object",
                    "required": ["dry_run", "total", "results"],
                    "properties": {
                        "dry_run": {"type": "boolean"},
                        "total": {"type": "integer"},
                        "cleared": {"type": "integer"},
                        "unchanged": {"type": "integer"},
                        "not_found": {"type": "integer"},
                        "rejected": {"type": "integer"},
                        "results": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "line": {"type": "integer"},
                                    "repo": {"type": "string"},
                                    "result": {"type": "string"},
                                    "facts_deleted": {"type": "integer"},
                                },
                            },
                        },
                    },
                },
                "ProjectFacetsQueueResponse": {
                    "type": "object",
                    "required": ["schema", "total", "items"],
                    "properties": {
                        "schema": {"type": "string"},
                        "total": {"type": "integer"},
                        "without_enrichment_row": {"type": "integer"},
                        "items": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "repo": {"type": "string"},
                                    "course": {"type": "string"},
                                    "scope": {"type": "string"},
                                    "cohort": {"type": "string"},
                                    "passed": {"type": "boolean"},
                                    "facets_version": {"type": "string"},
                                },
                            },
                        },
                    },
                },
                "ProjectFacetsVocabularyResponse": {
                    "type": "object",
                    "required": ["schema", "keys"],
                    "properties": {
                        "schema": {"type": "string"},
                        "scope": {"type": ["string", "null"]},
                        "scopes": {"type": "object"},
                        "keys": {"type": "array", "items": {"type": "object"}},
                        "aliases": {"type": "object"},
                    },
                },
                "RegistrationSourceCount": {
                    "type": "object",
                    "required": ["source", "label", "rows"],
                    "properties": {
                        "source": {"type": "string", "description": "Empty when unanswered."},
                        "label": {"type": "string"},
                        "rows": {"type": "integer", "minimum": 0},
                    },
                },
                "CourseRegistrationTotalsCohort": {
                    "type": "object",
                    "required": [
                        "cohort_id",
                        "cohort_slug",
                        "family_slug",
                        "rows",
                        "by_source",
                        "email_confirmed",
                        "status",
                        "baseline_count",
                        "excluded_pre_cutover_rows",
                        "site_total",
                    ],
                    "properties": {
                        "cohort_id": {"type": ["integer", "null"]},
                        "cohort_slug": {"type": ["string", "null"]},
                        "cohort_title": {"type": ["string", "null"]},
                        "family_slug": {"type": ["string", "null"]},
                        "family_title": {"type": ["string", "null"]},
                        "visible": {"type": ["boolean", "null"]},
                        "finished": {"type": ["boolean", "null"]},
                        "by_source": {
                            "type": "array",
                            "items": {"$ref": "#/components/schemas/RegistrationSourceCount"},
                        },
                        "rows": {"type": "integer", "minimum": 0},
                        "email_confirmed": {
                            "type": "object",
                            "properties": {
                                "true": {"type": "integer", "minimum": 0},
                                "false": {"type": "integer", "minimum": 0},
                            },
                        },
                        "status": {
                            "type": "object",
                            "properties": {
                                "pending": {"type": "integer", "minimum": 0},
                                "approved": {"type": "integer", "minimum": 0},
                                "rejected": {"type": "integer", "minimum": 0},
                            },
                        },
                        "baseline_count": {"type": "integer", "minimum": 0},
                        "excluded_pre_cutover_rows": {"type": "integer", "minimum": 0},
                        "site_total": {"type": "integer", "minimum": 0},
                    },
                },
                "AcademyReportResponse": {
                    "type": "object",
                    "required": ["pageviews", "signups"],
                    "properties": {
                        "pageviews": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "required": ["date", "page", "count"],
                                "properties": {
                                    "date": {"type": "string", "format": "date"},
                                    "page": {"type": "string"},
                                    "utm_source": {"type": "string"},
                                    "utm_medium": {"type": "string"},
                                    "utm_campaign": {"type": "string"},
                                    "utm_content": {"type": "string"},
                                    "count": {"type": "integer", "minimum": 0},
                                },
                            },
                        },
                        "signups": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "required": ["date", "kind", "signups", "confirmed"],
                                "properties": {
                                    "date": {"type": "string", "format": "date"},
                                    "kind": {"type": "string"},
                                    "program": {"type": "string"},
                                    "origin": {"type": "string"},
                                    "is_test": {"type": "boolean"},
                                    "signups": {"type": "integer", "minimum": 0},
                                    "confirmed": {"type": "integer", "minimum": 0},
                                },
                            },
                        },
                    },
                },
                "CourseRegistrationTotalsResponse": {
                    "type": "object",
                    "required": ["family", "cohorts", "null_cohort", "totals"],
                    "properties": {
                        "family": {"type": ["string", "null"]},
                        "cohorts": {
                            "type": "array",
                            "items": {
                                "$ref": "#/components/schemas/CourseRegistrationTotalsCohort"
                            },
                        },
                        "null_cohort": {
                            "oneOf": [
                                {"$ref": "#/components/schemas/CourseRegistrationTotalsCohort"},
                                {"type": "null"},
                            ]
                        },
                        "totals": {
                            "type": "object",
                            "required": [
                                "rows",
                                "by_source",
                                "email_confirmed",
                                "status",
                                "baseline_count",
                                "excluded_pre_cutover_rows",
                                "site_total",
                                "rows_excluding_null_cohort",
                                "site_total_excluding_null_cohort",
                            ],
                            "properties": {
                                "by_source": {
                                    "type": "array",
                                    "items": {
                                        "$ref": "#/components/schemas/RegistrationSourceCount"
                                    },
                                },
                                "rows": {"type": "integer", "minimum": 0},
                                "email_confirmed": {"type": "object"},
                                "status": {"type": "object"},
                                "baseline_count": {"type": "integer", "minimum": 0},
                                "excluded_pre_cutover_rows": {"type": "integer", "minimum": 0},
                                "site_total": {"type": "integer", "minimum": 0},
                                "rows_excluding_null_cohort": {"type": "integer", "minimum": 0},
                                "site_total_excluding_null_cohort": {
                                    "type": "integer",
                                    "minimum": 0,
                                },
                            },
                        },
                    },
                },
                "EventRegistrationTotalsEvent": {
                    "type": "object",
                    "required": [
                        "event_id",
                        "public_id",
                        "slug",
                        "title",
                        "status",
                        "is_published",
                        "start_datetime",
                        "site_count",
                        "no_dedup_count",
                        "all_status_count",
                        "provider",
                        "native",
                    ],
                    "properties": {
                        "event_id": {"type": "integer"},
                        "identity_id": {"type": "string"},
                        "public_id": {"type": ["integer", "null"]},
                        "slug": {"type": "string"},
                        "title": {"type": "string"},
                        "status": {"type": "string"},
                        "is_published": {"type": "boolean"},
                        "start_datetime": {"type": "string"},
                        "site_count": {"type": "integer", "minimum": 0},
                        "no_dedup_count": {"type": "integer", "minimum": 0},
                        "all_status_count": {"type": "integer", "minimum": 0},
                        "provider": {
                            "type": "object",
                            "properties": {
                                "by_status": {"type": "object"},
                                "eligible": {"type": "integer", "minimum": 0},
                                "total": {"type": "integer", "minimum": 0},
                            },
                        },
                        "native": {
                            "type": "object",
                            "properties": {
                                "by_status": {"type": "object"},
                                "counted": {"type": "integer", "minimum": 0},
                                "total": {"type": "integer", "minimum": 0},
                            },
                        },
                    },
                },
                "EventRegistrationTotalsResponse": {
                    "type": "object",
                    "required": ["events", "totals", "top", "published_only"],
                    "properties": {
                        "events": {
                            "type": "array",
                            "items": {"$ref": "#/components/schemas/EventRegistrationTotalsEvent"},
                        },
                        "totals": {
                            "type": "object",
                            "required": [
                                "events",
                                "site_total",
                                "no_dedup_total",
                                "all_status_total",
                            ],
                            "properties": {
                                "events": {"type": "integer", "minimum": 0},
                                "site_total": {"type": "integer", "minimum": 0},
                                "no_dedup_total": {"type": "integer", "minimum": 0},
                                "all_status_total": {"type": "integer", "minimum": 0},
                            },
                        },
                        "top": {"type": ["integer", "null"]},
                        "published_only": {"type": "boolean"},
                    },
                },
                "EventLivestreamResponse": {
                    "type": "object",
                    "required": ["livestream"],
                    "properties": {"livestream": {"type": "object"}},
                },
                "EventLivestreamUpdate": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {
                        "mode": {"type": "string"},
                        "zoom_meeting_id": {"type": "string"},
                        "source_ref": {"type": "string"},
                        "privacy": {"type": "string"},
                    },
                },
                "LivestreamRehearsalCreate": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["idempotency_key", "scheduled_start"],
                    "properties": {
                        "idempotency_key": {"type": "string", "maxLength": 128},
                        "scheduled_start": {"type": "string", "format": "date-time"},
                        "title": {"type": "string", "maxLength": 200},
                        "zoom_meeting_id": {"type": "string", "maxLength": 20},
                    },
                },
                "LivestreamRehearsalResponse": {
                    "type": "object",
                    "required": ["rehearsal"],
                    "properties": {
                        "rehearsal": {"type": "object"},
                        "replayed": {"type": "boolean"},
                    },
                },
                "LivestreamRehearsalCleanupResponse": {
                    "type": "object",
                    "required": ["deleted", "broadcast_id"],
                    "properties": {
                        "deleted": {"type": "boolean"},
                        "broadcast_id": {"type": "string"},
                        "watch_url": {"type": ["string", "null"]},
                    },
                },
                "APIError": _error_schema(),
            },
        },
    }


def _query_parameter(name: str, schema_type: str, description: str = "") -> dict[str, Any]:
    parameter: dict[str, Any] = {
        "name": name,
        "in": "query",
        "required": False,
        "schema": {"type": schema_type},
    }
    if description:
        parameter["description"] = description
    return parameter


#: Query parameters of the ``courses.project_enrichment`` reads.
_PROJECT_ENRICHMENT_PARAMETERS: dict[str, list[dict[str, Any]]] = {
    "courses.project_enrichment.read": [
        _query_parameter("submission", "integer", "A project submission id."),
        _query_parameter("repo", "string", "A GitHub repository URL or owner/name."),
    ],
    "courses.project_facets.read": [
        _query_parameter("submission", "integer", "A project submission id."),
        _query_parameter("repo", "string", "A GitHub repository URL or owner/name."),
    ],
    "courses.project_facets.vocabulary": [
        _query_parameter("course", "string", "Scope code (de, ml, ...) or course family slug."),
    ],
    "courses.project_facets.queue": [
        _query_parameter("course", "string", "Scope code or course family slug."),
        _query_parameter("passed", "boolean", "Only repos with a passed submission (default)."),
        _query_parameter("pending", "boolean", "Only repos not yet extracted (default)."),
        _query_parameter("limit", "integer", "At most this many items (default 5000)."),
    ],
    "courses.project_enrichment.missing": [
        _query_parameter("course", "string", "Course family slug."),
        _query_parameter("cohort", "string", "Cohort slug or identifier."),
        _query_parameter("project", "string", "Project slug."),
        _query_parameter("limit", "integer", "Rows to return (1-1000, default 100)."),
        _query_parameter("offset", "integer", "Rows to skip."),
    ],
}


def _event_list_parameters() -> list[dict[str, Any]]:
    """Query parameters of ``GET /api/v1/admin/events`` (``events.admin_services.list_events``)."""

    from events.admin_services import DEFAULT_EVENT_LIST_LIMIT, MAX_EVENT_LIST_LIMIT

    flag = {"type": "string", "enum": ["true", "false", "1", "0", "yes", "no"]}
    return [
        {
            "name": "limit",
            "in": "query",
            "required": False,
            "description": (
                f"Rows to return, newest first (soonest first with upcoming). "
                f"Default {DEFAULT_EVENT_LIST_LIMIT}; the response's has_more says whether "
                "more rows matched."
            ),
            "schema": {
                "type": "integer",
                "minimum": 1,
                "maximum": MAX_EVENT_LIST_LIMIT,
                "default": DEFAULT_EVENT_LIST_LIMIT,
            },
        },
        {"name": "status", "in": "query", "required": False, "schema": {"type": "string"}},
        {"name": "upcoming", "in": "query", "required": False, "schema": flag},
        {"name": "past", "in": "query", "required": False, "schema": flag},
        {"name": "public_id", "in": "query", "required": False, "schema": {"type": "integer"}},
        {"name": "slug", "in": "query", "required": False, "schema": {"type": "string"}},
    ]


def render_document() -> str:
    return json.dumps(generate_document(), indent=2, sort_keys=True) + "\n"
