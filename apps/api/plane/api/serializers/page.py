# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

# SPD: páginas na API v1 (no Plane CE só existem na API interna do app).

from rest_framework import serializers

from .base import BaseSerializer
from plane.db.models import Page
from plane.utils.content_validator import validate_html_content


class PageAPISerializer(BaseSerializer):
    """Página como a API v1 devolve: com o corpo em HTML, sem o binário Yjs do editor."""

    project_ids = serializers.SerializerMethodField()

    class Meta:
        model = Page
        fields = [
            "id",
            "name",
            "description_html",
            "description_stripped",
            "owned_by",
            "access",
            "color",
            "parent",
            "is_locked",
            "archived_at",
            "workspace",
            "project_ids",
            "view_props",
            "logo_props",
            "external_id",
            "external_source",
            "created_at",
            "updated_at",
            "created_by",
            "updated_by",
        ]
        read_only_fields = [
            "id",
            "description_stripped",
            "owned_by",
            "parent",
            "is_locked",
            "archived_at",
            "workspace",
            "project_ids",
            "created_at",
            "updated_at",
            "created_by",
            "updated_by",
        ]

    def get_project_ids(self, obj):
        return [str(pid) for pid in obj.project_pages.filter(deleted_at__isnull=True).values_list("project_id", flat=True)]

    def to_representation(self, instance):
        data = super().to_representation(instance)
        # Nomes que o plane-sdk (e o plane-mcp-server) esperam
        data["parent_id"] = data.get("parent")
        data["projects"] = data.get("project_ids")
        return data

    def validate_description_html(self, value):
        if not value:
            return "<p></p>"
        is_valid, error_message, sanitized_html = validate_html_content(value)
        if not is_valid:
            raise serializers.ValidationError(error_message)
        return sanitized_html if sanitized_html is not None else value

    def validate_access(self, value):
        if value not in (Page.PUBLIC_ACCESS, Page.PRIVATE_ACCESS):
            raise serializers.ValidationError("access deve ser 0 (pública) ou 1 (privada)")
        return value
