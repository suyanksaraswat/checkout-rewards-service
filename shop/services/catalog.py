from django.db import transaction

from shop import errors
from shop.models import Product


def list_products():
    return Product.objects.all()


def get_product(product_id: str) -> Product:
    product = Product.objects.filter(pk=product_id).first()
    if product is None:
        raise errors.ProductNotFound("Product not found.", product_id=product_id)
    return product


def update_product(product_id: str, **changes) -> Product:
    """Admin edit. Locks the row so it serializes with checkouts that are decrementing its stock."""
    with transaction.atomic():
        product = Product.objects.select_for_update().filter(pk=product_id).first()
        if product is None:
            raise errors.ProductNotFound("Product not found.", product_id=product_id)
        for field, value in changes.items():
            setattr(product, field, value)
        product.save()
    return product
