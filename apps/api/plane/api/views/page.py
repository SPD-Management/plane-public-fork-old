# Copyright (c) 2023-present Plane Software, Inc. and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

# SPD: páginas de projeto na API v1 (autenticação por X-API-Key).
# Os caminhos seguem os que o plane-sdk / plane-mcp-server usam:
#   GET/POST          workspaces/<slug>/projects/<project_id>/pages/
#   GET/PATCH         workspaces/<slug>/projects/<project_id>/pages/<page_id>/
#   POST/DELETE       workspaces/<slug>/projects/<project_id>/pages/<page_id>/archive/
# As regras de acesso são as do app (ProjectPagePermission + página privada só para o dono).

# Python imports
import json
from datetime import datetime

# Django imports
from django.core.serializers.json import DjangoJSONEncoder
from django.db.models import Q

# Third party imports
from rest_framework import status
from rest_framework.response import Response

# Module imports
from plane.api.serializers import PageAPISerializer
from plane.app.permissions import ProjectPagePermission
from plane.app.views.page.base import unarchive_archive_page_and_descendants
from plane.bgtasks.page_transaction_task import page_transaction
from plane.bgtasks.page_version_task import track_page_version
from plane.db.models import Page, Project, ProjectMember, ProjectPage, UserFavorite
from .base import BaseAPIView


def _project_pages(request, slug, project_id):
    """Páginas do projeto que o usuário pode ver: públicas ou dele."""
    return (
        Page.objects.filter(
            workspace__slug=slug,
            project_pages__project_id=project_id,
            project_pages__deleted_at__isnull=True,
        )
        .filter(Q(owned_by=request.user) | Q(access=Page.PUBLIC_ACCESS))
        .distinct()
    )


def _guest_restricted(request, slug, project_id):
    """Convidado só vê páginas de outros se o projeto liberar (mesma regra do app)."""
    is_guest = ProjectMember.objects.filter(
        workspace__slug=slug, project_id=project_id, member=request.user, role=5, is_active=True
    ).exists()
    return is_guest and not Project.objects.get(pk=project_id).guest_view_all_features


class PageListCreateAPIEndpoint(BaseAPIView):
    """Listar e criar páginas de um projeto."""

    serializer_class = PageAPISerializer
    model = Page
    permission_classes = [ProjectPagePermission]
    use_read_replica = True

    def get(self, request, slug, project_id):
        pages = _project_pages(request, slug, project_id).select_related("owned_by")
        archived = request.query_params.get("archived", "").lower()
        if archived == "true":
            pages = pages.filter(archived_at__isnull=False)
        elif archived != "all":
            pages = pages.filter(archived_at__isnull=True)
        if _guest_restricted(request, slug, project_id):
            pages = pages.filter(owned_by=request.user)
        return self.paginate(
            request=request,
            queryset=pages.order_by("-created_at", "id"),
            on_results=lambda results: PageAPISerializer(results, many=True).data,
            default_per_page=50,
        )

    def post(self, request, slug, project_id):
        serializer = PageAPISerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        parent_id = request.data.get("parent_id") or request.data.get("parent")
        if parent_id and not _project_pages(request, slug, project_id).filter(pk=parent_id).exists():
            return Response({"error": "Página pai não encontrada neste projeto"}, status=status.HTTP_404_NOT_FOUND)

        project = Project.objects.get(pk=project_id, workspace__slug=slug)
        # description_binary fica vazio: o servidor live gera o binário a partir do HTML
        # quando a página for aberta no editor.
        page = serializer.save(
            workspace_id=project.workspace_id,
            owned_by_id=request.user.id,
            parent_id=parent_id or None,
            description_binary=None,
        )
        ProjectPage.objects.create(
            workspace_id=project.workspace_id,
            project_id=project_id,
            page_id=page.id,
            created_by_id=request.user.id,
            updated_by_id=request.user.id,
        )
        page_transaction.delay(
            new_description_html=page.description_html,
            old_description_html=None,
            page_id=str(page.id),
        )
        return Response(PageAPISerializer(page).data, status=status.HTTP_201_CREATED)


class PageDetailAPIEndpoint(BaseAPIView):
    """Ler e editar uma página."""

    serializer_class = PageAPISerializer
    model = Page
    permission_classes = [ProjectPagePermission]

    def get(self, request, slug, project_id, page_id):
        page = _project_pages(request, slug, project_id).filter(pk=page_id).first()
        if page is None:
            return Response({"error": "Page not found"}, status=status.HTTP_404_NOT_FOUND)
        if page.owned_by_id != request.user.id and _guest_restricted(request, slug, project_id):
            return Response({"error": "You are not allowed to view this page"}, status=status.HTTP_403_FORBIDDEN)
        return Response(PageAPISerializer(page).data, status=status.HTTP_200_OK)

    def patch(self, request, slug, project_id, page_id):
        page = _project_pages(request, slug, project_id).filter(pk=page_id).first()
        if page is None:
            return Response({"error": "Page not found"}, status=status.HTTP_404_NOT_FOUND)
        if page.is_locked:
            return Response({"error": "Page is locked"}, status=status.HTTP_400_BAD_REQUEST)
        if page.archived_at:
            return Response({"error": "Page is archived"}, status=status.HTTP_400_BAD_REQUEST)
        if "access" in request.data and request.data["access"] != page.access and page.owned_by_id != request.user.id:
            return Response(
                {"error": "Access cannot be updated since this page is owned by someone else"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        old_description_html = page.description_html
        serializer = PageAPISerializer(page, data=request.data, partial=True)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        changes_body = "description_html" in serializer.validated_data
        if changes_body:
            # O editor guarda o documento num binário Yjs; o HTML é só uma cópia.
            # Zerar o binário faz o servidor live regerá-lo a partir do novo HTML
            # na próxima abertura (mesmo caminho do "duplicar página" do app).
            serializer.save(description_binary=None, description_json={})
            page_transaction.delay(
                new_description_html=page.description_html,
                old_description_html=old_description_html,
                page_id=str(page_id),
            )
            track_page_version.delay(
                page_id=str(page_id),
                existing_instance=json.dumps({"description_html": old_description_html}, cls=DjangoJSONEncoder),
                user_id=str(request.user.id),
            )
        else:
            serializer.save()
        return Response(PageAPISerializer(page).data, status=status.HTTP_200_OK)


class PageArchiveAPIEndpoint(BaseAPIView):
    """Arquivar (POST) e desarquivar (DELETE) uma página."""

    model = Page
    permission_classes = [ProjectPagePermission]

    def _get_page(self, request, slug, project_id, page_id):
        page = _project_pages(request, slug, project_id).filter(pk=page_id).first()
        if page is None:
            return None, Response({"error": "Page not found"}, status=status.HTTP_404_NOT_FOUND)
        is_admin = ProjectMember.objects.filter(
            project_id=project_id, member=request.user, is_active=True, role=20
        ).exists()
        if not is_admin and page.owned_by_id != request.user.id:
            return None, Response(
                {"error": "Only the owner or admin can archive the page"}, status=status.HTTP_403_FORBIDDEN
            )
        return page, None

    def post(self, request, slug, project_id, page_id):
        page, error = self._get_page(request, slug, project_id, page_id)
        if error:
            return error
        UserFavorite.objects.filter(
            entity_type="page", entity_identifier=page_id, project_id=project_id, workspace__slug=slug
        ).delete()
        now = datetime.now()
        unarchive_archive_page_and_descendants(page_id, now)
        return Response({"archived_at": str(now.date())}, status=status.HTTP_200_OK)

    def delete(self, request, slug, project_id, page_id):
        page, error = self._get_page(request, slug, project_id, page_id)
        if error:
            return error
        if page.parent_id and page.parent.archived_at:
            page.parent = None
            page.save(update_fields=["parent"])
        unarchive_archive_page_and_descendants(page_id, None)
        return Response(status=status.HTTP_204_NO_CONTENT)
