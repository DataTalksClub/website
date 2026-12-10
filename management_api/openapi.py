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
    fields["inside"] = {
        "type": "array",
        "maxItems": 8,
        "items": {"type": "string", "maxLength": 400},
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
                    },
                },
                "CohortCertificateIssueResponse": {
                    "type": "object",
                    "properties": {
                        "cohort": {"type": "string"},
                        "date": {"type": "string"},
                        "graduate_count": {"type": "integer"},
                        "graduates": {"type": "array", "items": {"type": "object"}},
                        "executed": {"type": "boolean"},
                        "issued": {"type": "array", "items": {"type": "object"}},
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
                "APIError": _error_schema(),
            },
        },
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
