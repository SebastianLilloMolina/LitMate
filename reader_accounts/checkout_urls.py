from django.urls import path
from . import checkout_views as checkout
from . import webpay_views

urlpatterns = [
    path('suscripciones/webpay/retorno/', webpay_views.returned, name='webpay_return'),
    path('suscripciones/pedido/<uuid:order_id>/webpay/', webpay_views.start, name='webpay_start'),
    path('suscripciones/checkout/<slug:plan_slug>/', checkout.checkout, name='sim_checkout'),
    path('suscripciones/checkout/<slug:plan_slug>/metodo/', checkout.methods, name='sim_methods'),
    path('suscripciones/pedido/<uuid:order_id>/', checkout.order, name='sim_order'),
    path('suscripciones/pedido/<uuid:order_id>/confirmar/', checkout.confirm, name='sim_confirm'),
    path('suscripciones/pedido/<uuid:order_id>/consultar/', checkout.refresh_order, name='sim_refresh_order'),
    path('suscripciones/pedido/<uuid:order_id>/cancelar/', checkout.cancel_order, name='sim_cancel_order'),
    path('suscripciones/comprobante/<uuid:order_id>/', checkout.receipt, name='sim_receipt'),
    path('suscripciones/cambio/<int:payment_id>/', checkout.free_receipt, name='sim_free_receipt'),
    path('suscripciones/mi-suscripcion/', checkout.subscription, name='sim_subscription'),
    path('suscripciones/gestion/lector-pro/', checkout.cancel_subscription, {'prefer_pro': True}, name='schedule_pro'),
    path('suscripciones/gestion/cancelar/', checkout.cancel_subscription, name='sim_cancel_subscription'),
    path('suscripciones/gestion/reactivar/', checkout.cancel_subscription, {'reactivate': True},
         name='sim_reactivate_subscription'),
    path('suscripciones/gestion/gratuito/', checkout.switch_free, name='sim_switch_free'),
    path('cuenta/pagos/', checkout.history, name='sim_history'),
]
