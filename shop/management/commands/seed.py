from django.core.management.base import BaseCommand

from shop.models import Product

PRODUCTS = [
    ("tshirt", "Classic T-Shirt", 1999, 100),
    ("mug", "Ceramic Mug", 1250, 50),
    ("notebook", "Dotted Notebook", 899, 200),
    ("sticker", "Sticker Pack", 333, 500),
    ("headphones", "Wireless Headphones", 7999, 25),
    ("lamp-limited", "Limited Edition Desk Lamp", 14999, 3),
]


class Command(BaseCommand):
    help = "Create the demo catalogue. Existing products are left untouched, so it is safe to re-run."

    def handle(self, *args, **options):
        created = 0
        for pid, name, price, stock in PRODUCTS:
            _, was_created = Product.objects.get_or_create(
                pk=pid, defaults={"name": name, "unit_price_cents": price, "stock": stock}
            )
            created += was_created
        self.stdout.write(f"Seeded {created} new product(s); {len(PRODUCTS) - created} already existed.")
