"""The picture at the top of printed bills."""

import base64
from io import BytesIO

from rest_framework import parsers, serializers
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.common.audit import log_action
from apps.common.permissions import HasRestaurantPermission
from apps.restaurants.models import BillBanner

# An 80 mm printer has 576 dots across. A taller picture would push the bill off the first page.
WIDTH, HEIGHT = 576, 260
LIMIT = 5 * 1024 * 1024


def ready_for_printer(upload) -> dict:
    """Any picture to a small grey one on white, without the photo's own hidden details."""
    from PIL import Image, ImageOps

    try:
        with Image.open(upload) as found:
            if found.width * found.height > 40_000_000:
                raise serializers.ValidationError({"image": "This picture is too large. Use one under 40 megapixels"})
            picture = ImageOps.exif_transpose(found).convert("RGBA")
    except serializers.ValidationError:
        raise
    except Exception as exc:
        raise serializers.ValidationError({"image": "This file is not a picture"}) from exc
    page = Image.new("RGBA", picture.size, "white")
    page.alpha_composite(picture)
    grey = page.convert("L")
    grey.thumbnail((WIDTH, HEIGHT))
    out = BytesIO()
    grey.quantize(16).save(out, "PNG", optimize=True)
    data = base64.b64encode(out.getvalue()).decode()
    return {"image": f"data:image/png;base64,{data}", "width": grey.width, "height": grey.height}


class BillBannerView(APIView):
    permission_classes = [HasRestaurantPermission]
    permission_scope = "settings"
    parser_classes = [parsers.MultiPartParser]

    def get_permissions(self):
        # Changing settings includes taking the picture away.
        self.permission_action = "View" if self.request.method in ("GET", "HEAD", "OPTIONS") else "Edit"
        return super().get_permissions()

    def get(self, request):
        banner = BillBanner.objects.filter(restaurant=request.restaurant).first()
        return Response({"image": banner.image if banner else ""})

    def put(self, request):
        upload = request.FILES.get("image")
        if upload is None:
            raise serializers.ValidationError({"image": "Choose a picture"})
        if upload.size > LIMIT:
            raise serializers.ValidationError({"image": "The picture must be 5 MB or smaller"})
        banner, _ = BillBanner.objects.update_or_create(restaurant=request.restaurant, defaults=ready_for_printer(upload))
        log_action(request, "settings.bill_banner_changed", request.restaurant)
        return Response({"image": banner.image})

    def delete(self, request):
        BillBanner.objects.filter(restaurant=request.restaurant).delete()
        log_action(request, "settings.bill_banner_removed", request.restaurant)
        return Response(status=204)
