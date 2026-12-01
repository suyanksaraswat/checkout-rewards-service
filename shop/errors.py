"""Domain errors. Each carries a stable machine-readable code and the HTTP status it maps to."""


class DomainError(Exception):
    status = 400
    code = "BAD_REQUEST"

    def __init__(self, message: str, **details):
        super().__init__(message)
        self.message = message
        self.details = details


class NotFound(DomainError):
    status = 404
    code = "NOT_FOUND"


class CartNotFound(NotFound):
    code = "CART_NOT_FOUND"


class ProductNotFound(NotFound):
    code = "PRODUCT_NOT_FOUND"


class OrderNotFound(NotFound):
    code = "ORDER_NOT_FOUND"


class ItemNotInCart(NotFound):
    code = "ITEM_NOT_IN_CART"


class Conflict(DomainError):
    status = 409
    code = "CONFLICT"


class CartNotOpen(Conflict):
    code = "CART_NOT_OPEN"


class CartAlreadyCheckedOut(Conflict):
    code = "CART_ALREADY_CHECKED_OUT"


class InsufficientStock(Conflict):
    code = "INSUFFICIENT_STOCK"


class PriceChanged(Conflict):
    code = "PRICE_CHANGED"


class CouponAlreadyRedeemed(Conflict):
    code = "COUPON_ALREADY_REDEEMED"


class NoEligibleMilestone(Conflict):
    code = "NO_ELIGIBLE_MILESTONE"


class Unprocessable(DomainError):
    status = 422
    code = "UNPROCESSABLE"


class CartEmpty(Unprocessable):
    code = "CART_EMPTY"


class ProductUnavailable(Unprocessable):
    code = "PRODUCT_UNAVAILABLE"


class CouponInvalid(Unprocessable):
    code = "COUPON_INVALID"


class PaymentDeclined(DomainError):
    status = 402
    code = "PAYMENT_DECLINED"
