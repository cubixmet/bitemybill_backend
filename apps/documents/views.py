from django.apps import apps
from django.http import FileResponse, Http404
from rest_framework import serializers
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied
from rest_framework.response import Response

from apps.common.audit import log_action
from apps.common.errors import friendly_errors
from apps.common.permissions import HasRestaurantPermission
from apps.common.viewsets import TenantModelViewSet
from apps.documents.models import Attachment
from apps.documents.services import KINDS, MAX_FILES, MAX_SIZE, delete_attachment, read_type


class AttachmentSerializer(serializers.ModelSerializer):
    class Meta:
        model = Attachment
        fields = ("id", "kind", "target_id", "name", "content_type", "size", "created_at")


class AttachmentViewSet(TenantModelViewSet):
    """Photos and PDFs of bills. Whoever may see the bill may see its files."""

    permission_classes = [HasRestaurantPermission]
    queryset = Attachment.objects.all()
    serializer_class = AttachmentSerializer
    http_method_names = ["get", "post", "delete", "head", "options"]
    ordering = ["created_at"]

    def _check(self, kind, action_name):
        if kind not in KINDS:
            raise serializers.ValidationError({"kind": "Unknown kind of record"})
        membership = getattr(self.request, "membership", None)
        if membership and not membership.has_permission(KINDS[kind][1], action_name):
            raise PermissionDenied()

    def list(self, request, *args, **kwargs):
        kind, target = request.query_params.get("kind"), request.query_params.get("target")
        self._check(kind, "View")
        ids = serializers.UUIDField().run_validation(target)
        rows = self.get_queryset().filter(kind=kind, target_id=ids)
        return Response(self.get_serializer(rows, many=True).data)

    def create(self, request, *args, **kwargs):
        kind = request.data.get("kind")
        self._check(kind, "Create")
        target = serializers.UUIDField().run_validation(request.data.get("target"))
        model = apps.get_model(KINDS[kind][0])
        if not model.objects.filter(pk=target, restaurant=request.restaurant).exists():
            raise serializers.ValidationError({"detail": "Save the bill first, then add its file"})
        file = request.FILES.get("file")
        if file is None:
            raise serializers.ValidationError({"detail": "Choose a file"})
        if file.size > MAX_SIZE:
            raise serializers.ValidationError({"detail": "The file must be 10 MB or smaller"})
        if self.get_queryset().filter(kind=kind, target_id=target).count() >= MAX_FILES:
            raise serializers.ValidationError({"detail": f"A bill can have up to {MAX_FILES} files"})
        with friendly_errors():
            content_type = read_type(file)
        attachment = Attachment.objects.create(
            restaurant=request.restaurant,
            created_by=request.user,
            kind=kind,
            target_id=target,
            file=file,
            name=file.name[-160:],
            content_type=content_type,
            size=file.size,
        )
        log_action(request, "attachment.added", attachment, {"kind": kind, "target": str(target)})
        return Response(self.get_serializer(attachment).data, status=201)

    def retrieve(self, request, *args, **kwargs):
        attachment = self.get_object()
        self._check(attachment.kind, "View")
        return Response(self.get_serializer(attachment).data)

    def perform_destroy(self, instance):
        self._check(instance.kind, "Edit")
        log_action(self.request, "attachment.deleted", instance, {"name": instance.name})
        delete_attachment(instance)

    @action(detail=True, methods=["get"])
    def file(self, request, pk=None):
        attachment = self.get_object()
        self._check(attachment.kind, "View")
        try:
            stream = attachment.file.open("rb")
        except FileNotFoundError as exc:
            raise Http404("The file is missing") from exc
        response = FileResponse(stream, content_type=attachment.content_type, filename=attachment.name)
        response["X-Content-Type-Options"] = "nosniff"
        response["Cache-Control"] = "private, max-age=3600"
        return response
