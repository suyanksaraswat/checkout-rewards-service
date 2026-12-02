from django.urls import path

from shop.api import views

urlpatterns = [
    path("products", views.ProductList.as_view()),
    path("products/<str:product_id>", views.ProductDetail.as_view()),
    path("carts", views.CartCreate.as_view()),
    path("carts/<str:cart_id>", views.CartDetail.as_view()),
    path("carts/<str:cart_id>/items/<str:product_id>", views.CartItem.as_view()),
    path("carts/<str:cart_id>/checkout", views.Checkout.as_view()),
    path("orders/<str:order_id>", views.OrderDetail.as_view()),
    path("admin/products/<str:product_id>", views.AdminProduct.as_view()),
    path("admin/coupons", views.AdminCoupons.as_view()),
    path("admin/report", views.AdminReport.as_view()),
    path("admin/events", views.AdminEvents.as_view()),
    path("health", views.Health.as_view()),
]
