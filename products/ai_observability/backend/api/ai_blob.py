import re
from typing import TYPE_CHECKING, cast

from django.conf import settings
from django.http import HttpResponse, StreamingHttpResponse

from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiResponse, extend_schema
from rest_framework import viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied
from rest_framework.request import Request

from posthog.api.routing import TeamAndOrgViewSetMixin
from posthog.api.streaming import ClosableAsyncStream, streaming_response
from posthog.storage import object_storage
from posthog.storage.object_storage import ObjectStorageRangeNotSatisfiable, StoredObjectStream

from products.access_control.backend.facade.api import (
    get_restricted_properties_with_group_type_index_for_team,
    split_restricted_property_names,
)
from products.ai_observability.backend.ai_blobs import blob_key
from products.ai_observability.backend.facade.limits import get_ai_event_limits

if TYPE_CHECKING:
    from posthog.models import User

SCRIPTABLE_IMAGE_MIMES = {"image/svg+xml"}
INLINE_MIME_PREFIXES = ("image/", "audio/", "video/")
INLINE_MIMES = {"application/pdf"}
SINGLE_BYTE_RANGE = re.compile(r"^bytes=(\d+-\d*|-\d+)$")
CACHE_CONTROL = "private, max-age=86400, immutable"


def _disposition(content_type: str | None) -> tuple[str, bool]:
    base_type = (content_type or "").split(";")[0].strip().lower()
    is_inline = base_type not in SCRIPTABLE_IMAGE_MIMES and (
        base_type.startswith(INLINE_MIME_PREFIXES) or base_type in INLINE_MIMES
    )
    return (base_type, False) if is_inline else ("application/octet-stream", True)


def _single_byte_range(header: str | None) -> str | None:
    return header if header and SINGLE_BYTE_RANGE.match(header) else None


def _bodiless_response(status: int, headers: dict[str, str] | None = None) -> HttpResponse:
    response = HttpResponse(status=status, headers=headers)
    # Django defaults to text/html, which makes CSPMiddleware attach the app's HTML policy instead of
    # `default-src 'none'`. A browser merges the headers of a 304 into its cached copy of the blob.
    del response["Content-Type"]
    return response


def _etag_matches(header: str | None, etag: str) -> bool:
    if not header:
        return False
    candidates = [candidate.strip().removeprefix("W/") for candidate in header.split(",")]
    return "*" in candidates or etag in candidates


class AIBlobViewSet(TeamAndOrgViewSetMixin, viewsets.ViewSet):
    # llm_analytics (not INTERNAL) so resource-level access controls apply to blob reads,
    # whether the caller uses a session or a personal API key. Listing "serve" as a read
    # action lets keys with the llm_analytics:read scope reach it.
    scope_object = "llm_analytics"
    scope_object_read_actions = ["serve"]

    def _content_is_restricted(self, request: Request) -> bool:
        # A blob is content-addressed and shared across events and properties, so the endpoint
        # cannot tell which property a hash came from. Any restricted AI content property denies the read.
        restrictions = get_restricted_properties_with_group_type_index_for_team(
            user=cast("User", request.user), team_id=self.team_id
        )
        return bool(
            set(split_restricted_property_names(restrictions).event) & set(get_ai_event_limits().heavy_properties)
        )

    @extend_schema(
        responses={
            (200, "*/*"): OpenApiTypes.BINARY,
            (206, "*/*"): OpenApiTypes.BINARY,
            304: OpenApiResponse(description="The `If-None-Match` header matches the blob's ETag."),
            403: OpenApiResponse(description="You do not have access to AI content properties in this project."),
            404: OpenApiResponse(description="No blob with this hash is stored for this project."),
            416: OpenApiResponse(description="The requested byte range is outside the blob."),
        },
        description=(
            "Returns the bytes of an AI blob stored for this project. "
            "Events reference a blob with a pointer in the form `phaiblob://v1/sha256/<hash>`. "
            "Replace the pointer with the path `v1/sha256/<hash>` under this endpoint to fetch it. "
            "Any query string on the pointer, such as `?mime=...&size=...`, is ignored. "
            "A blob never changes, so clients can cache it by hash. "
            "The `Range` header is supported for a single byte range."
        ),
        tags=["AI observability"],
    )
    @action(detail=False, methods=["GET"], url_path=r"v1/sha256/(?P<hash>[0-9a-f]{64})")
    def serve(self, request: Request, hash: str, **kwargs) -> HttpResponse | StreamingHttpResponse:
        if self._content_is_restricted(request):
            raise PermissionDenied("You do not have access to AI content properties.")
        etag = f'"{hash}"'
        if _etag_matches(request.headers.get("If-None-Match"), etag):
            return _bodiless_response(304, {"ETag": etag, "Cache-Control": CACHE_CONTROL})
        try:
            stream = object_storage.open_object(
                blob_key(self.team_id, hash),
                bucket=settings.AI_BLOB_S3_BUCKET,
                byte_range=_single_byte_range(request.headers.get("Range")),
            )
        except ObjectStorageRangeNotSatisfiable:
            return _bodiless_response(416, {"Accept-Ranges": "bytes"})
        if stream is None:
            return _bodiless_response(404)
        body = ClosableAsyncStream(stream.chunks, close=stream.close)
        try:
            return self._blob_response(request, stream, body, etag)
        except BaseException:
            body.close()
            raise

    def _blob_response(
        self, request: Request, stream: StoredObjectStream, body: ClosableAsyncStream, etag: str
    ) -> HttpResponse | StreamingHttpResponse:
        content_type, is_attachment = _disposition(stream.content_type)
        headers = {
            "Accept-Ranges": "bytes",
            "Cache-Control": CACHE_CONTROL,
            "ETag": etag,
            "X-Content-Type-Options": "nosniff",
        }
        if stream.content_length is not None:
            headers["Content-Length"] = str(stream.content_length)
        if stream.content_range:
            headers["Content-Range"] = stream.content_range
        if is_attachment:
            # Bare attachment: a filename here would override the frontend's `download` attribute.
            headers["Content-Disposition"] = "attachment"
        status = 206 if stream.content_range else 200
        if request.method == "HEAD":
            # Django's ASGI handler sends a streaming body for HEAD too, so HEAD gets an empty response.
            body.close()
            return HttpResponse(status=status, content_type=content_type, headers=headers)
        return streaming_response(body, content_type=content_type, status=status, headers=headers)
