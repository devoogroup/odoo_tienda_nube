# -*- coding: utf-8 -*-
import logging
import requests

import odoo
import json
from odoo import _, http
from odoo.http import request

_logger = logging.getLogger(__name__)
CORS = '*'

class TiendaNubeWebHook(http.Controller):

    # https://tiendanube.github.io/api-documentation/resources/webhook#rules-for-deduplication
    # verificamos segun 3 segundos de diferencia en creacion del ultimo webhook igual
    def duplicity_check(self, data):
        webhook_received = request.env['webhook.tn.received'].sudo().search([
            ('id_event_tn','=',data['id']),('event','=',data['event']),('store_id','=',data['store_id'])
            ],limit=1, order='create_date desc')
        if webhook_received and (odoo.fields.Datetime.now() - webhook_received.create_date).seconds < 3:
            return True
        return False

    def _fetch_order_json_tn(self, company, order_id):
        """Pre-carga el JSON completo de una orden desde la API de TN."""
        try:
            url = "https://api.tiendanube.com/v1/%s/orders/%s" % (company.tiendanube_id, order_id)
            response = requests.get(url, headers=company.get_headers_tn())
            if response.status_code == 200:
                return response.json()
            _logger.warning('[Webhook TN] TN respondió %s al pre-cargar orden id=%s', response.status_code, order_id)
        except Exception as e:
            _logger.warning('[Webhook TN] Error pre-cargando JSON orden %s: %s', order_id, e)
        return None

    def _tn_skip_order_updated(self):
        """True si el webhook es un order/updated que ninguna venta pide procesar.

        TN manda order/updated ante cualquier cambio de la orden y casi siempre en el mismo
        instante que el order/created, order/paid u order/cancelled de esa orden. Si se tomara
        el lock global, el webhook que sí importa rebotaría con 429.
        """
        try:
            data = json.loads(request.httprequest.get_data() or b'{}')
        except ValueError:
            return False
        if not isinstance(data, dict) or data.get('event') != 'order/updated' or not data.get('id'):
            return False
        order = request.env['sale.order'].sudo().search([('id_tn', '=', data['id'])], limit=1)
        if order and order._tn_wants_order_updated():
            return False
        _logger.info('[Webhook TN] order/updated id=%s ignorado sin tomar el lock: ninguna venta lo requiere', data['id'])
        return True

    @http.route('/webhook_tn/<string:code_event>', auth='public', cors=CORS, csrf=False)
    def TiendaNubeWebHook(self, **kw):

        # order/updated que no interesa: responder antes del lock para no bloquear a los demás.
        if self._tn_skip_order_updated():
            return request.make_response(
                json.dumps({"mensaje": "Operación ignorada"}),
                headers={'Content-Type': 'application/json'},
                status=200
            )

        # Verificación de locking
        lock_name = 'webhook_processing'
        if request.env['ir.config_parameter'].sudo().get_param(lock_name) == 'En uso':
            return request.make_response(
                json.dumps({"mensaje": "Otra solicitud está en proceso"}),
                headers={'Content-Type': 'application/json'},
                status=429
            )

        request.env['ir.config_parameter'].sudo().set_param(lock_name, 'En uso')
        request.env.cr.commit()

        webhook_received_id = None
        data = {}

        try:
            data = json.loads(request.httprequest.get_data())
            _logger.info(
                '[Webhook TN] Payload recibido — event=%s id=%s store_id=%s | IP=%s code_event=%s',
                data.get('event'), data.get('id'), data.get('store_id'),
                request.httprequest.remote_addr, kw.get('code_event'),
            )

            # Verificacion de duplicidad
            if self.duplicity_check(data):
                _logger.info('[Webhook TN] Evento duplicado ignorado: %s id=%s', data.get('event'), data.get('id'))
                return request.make_response(
                    json.dumps({"mensaje": "Operación duplicada"}),
                    headers={'Content-Type': 'application/json'},
                    status=200
                )
            else:
                webhook_received = request.env['webhook.tn.received'].sudo().create({
                    'name': 'Evento: ' + data['event'] + ' - ID: ' + str(data['id']) + ' - Store ID:' + str(data['store_id']),
                    'id_event_tn': data['id'],
                    'event': data['event'],
                    'store_id': data['store_id'],
                })
                webhook_received_id = webhook_received.id
                request.env.cr.commit()

            if 'code_event' in kw:
                code_event = kw['code_event']
                webhook = request.env['webhook.tn'].sudo().search([
                    ('url','=',request.env['ir.config_parameter'].sudo().get_param('web.base.url') + '/webhook_tn/' + code_event)
                    ],limit=1)
                exitoso = False

                company_id = webhook.company_id if webhook.company_id else None
                if not webhook:
                    _logger.warning(
                        '[Webhook TN] No se encontró webhook.tn para code_event=%s — '
                        'verificar que el webhook esté registrado en Odoo (evento=%s id=%s)',
                        code_event, data.get('event'), data.get('id'),
                    )
                if webhook:
                    # CATEGORIAS
                    if webhook.event == 'category/updated':
                        category = request.env['category.tn'].sudo().search([
                            ('tn_id','=',data['id'])
                            ],limit=1)
                        if category:
                            category.sudo().with_company(company_id).update_category_tn_odoo()
                        exitoso = True

                    elif webhook.event == 'category/created':
                        webhook.company_id.sudo().get_all_categories_tn()
                        exitoso = True

                    elif webhook.event == 'category/deleted':
                        category = request.env['category.tn'].sudo().search([
                            ('tn_id','=',data['id'])
                            ],limit=1)
                        if category:
                            category.sudo().unlink()
                        exitoso = True

                    # PRODUCTOS
                    elif webhook.event == 'product/deleted':
                        product = request.env['product.template'].sudo().search([
                            ('id_tn','=',data['id'])
                            ],limit=1)
                        if product:
                            product.sudo().write({
                                'active': False,
                                'name': product.name + ' #Producto eliminado desde Tienda Nube',
                                'barcode': False,
                                'default_code': False,
                            })
                        exitoso = True

                    elif webhook.event == 'product/created':
                        try:
                            product = request.env['product.template'].sudo().search([
                                ('id_tn','=',data['id'])
                                ],limit=1)
                            if not product:
                                product = request.env['product.template'].with_company(company_id).sudo().create({
                                    'id_tn': data['id'],
                                    'name': 'Nuevo Producto TN id: ' + str(data['id']),
                                })
                            product.sudo().with_company(company_id).create_update_product_from_tn()
                            exitoso = True
                        except Exception as e:
                            _logger.error('[Webhook TN] product/created id=%s: %s', data.get('id'), str(e), exc_info=True)
                            return request.make_response(
                                json.dumps({"mensaje": "Error al crear el producto"}),
                                headers={'Content-Type': 'application/json'},
                                status=500
                            )

                    elif webhook.event == 'product/updated':
                        product = request.env['product.template'].sudo().search([
                            ('id_tn','=',data['id'])
                            ],limit=1)
                        if product and (odoo.fields.Datetime.now() - product.write_date).seconds > 120:
                            try:
                                product.sudo().with_company(company_id).create_update_product_from_tn()
                            except Exception as e:
                                _logger.error('[Webhook TN] product/updated id=%s: %s', data.get('id'), str(e), exc_info=True)
                                return request.make_response(
                                    json.dumps({"mensaje": "Error al actualizar el producto"}),
                                    headers={'Content-Type': 'application/json'},
                                    status=500
                                )
                        exitoso = True

                    # ORDENES
                    # order/created: siempre crea en borrador, nunca confirma
                    elif webhook.event == 'order/created':
                        _logger.info('[Webhook TN] order/created — id_tn=%s store_id=%s', data['id'], data.get('store_id'))
                        order = request.env['sale.order'].sudo().search([
                            ('id_tn','=',data['id'])
                            ],limit=1)
                        if not order:
                            order_json = self._fetch_order_json_tn(company_id, data['id'])
                            if order_json and webhook_received_id:
                                request.env['webhook.tn.received'].sudo().browse(webhook_received_id).write({
                                    'json_tn': json.dumps(order_json, ensure_ascii=False),
                                })
                                request.env.cr.commit()

                            if not order_json:
                                _logger.warning(
                                    '[Webhook TN] order/created id_tn=%s — IGNORADA: no se pudo obtener JSON desde TN '
                                    '(API falló o devolvió vacío)',
                                    data['id'],
                                )
                            elif not order_json.get('number'):
                                # TN dispara order/created antes de asignar número (checkout en proceso / carrito abandonado)
                                customer_email = (
                                    order_json.get('contact_email')
                                    or (order_json.get('customer') or {}).get('email', '?')
                                )
                                _logger.info(
                                    '[Webhook TN] order/created id_tn=%s — IGNORADA: sin número de venta TN asignado. '
                                    'number=%s payment_status=%s status=%s total=%s customer=%s',
                                    data['id'],
                                    order_json.get('number'),
                                    order_json.get('payment_status'),
                                    order_json.get('status'),
                                    order_json.get('total'),
                                    customer_email,
                                )
                            else:
                                _logger.info(
                                    '[Webhook TN] order/created id_tn=%s — número TN: %s, payment_status=%s, '
                                    'total=%s — creando sale.order...',
                                    data['id'],
                                    order_json.get('number'),
                                    order_json.get('payment_status'),
                                    order_json.get('total'),
                                )
                                order = request.env['sale.order'].with_company(company_id).sudo().create({
                                    'id_tn': data['id'],
                                    'partner_id': request.env.company.sudo().partner_id.id,
                                    'name': 'Orden TN id: ' + str(data['id']),
                                })
                                try:
                                    order.sudo().with_company(company_id).create_order_from_tn()
                                    _logger.info(
                                        '[Webhook TN] order/created id_tn=%s — orden %s procesada correctamente '
                                        '(state=%s, missing_products=%s)',
                                        data['id'], order.name, order.state,
                                        getattr(order, 'tn_has_missing_products', '?'),
                                    )
                                except Exception as e:
                                    _logger.error(
                                        '[Webhook TN] order/created id_tn=%s — error en create_order_from_tn: %s',
                                        data['id'], str(e), exc_info=True,
                                    )
                        else:
                            _logger.info(
                                '[Webhook TN] order/created id_tn=%s — orden ya existe (%s, state=%s), ignorando',
                                data['id'], order.name, order.state,
                            )
                        exitoso = True

                    # order/paid: crea y valida; si existe en borrador, valida
                    elif webhook.event == 'order/paid':
                        _logger.info('[Webhook TN] order/paid id=%s', data['id'])
                        order = request.env['sale.order'].sudo().search([
                            ('id_tn','=',data['id'])
                            ],limit=1)
                        order_json = self._fetch_order_json_tn(company_id, data['id'])
                        if order_json and webhook_received_id:
                            request.env['webhook.tn.received'].sudo().browse(webhook_received_id).write({
                                'json_tn': json.dumps(order_json, ensure_ascii=False),
                            })
                            request.env.cr.commit()
                        _TN_TERMINAL_STATUSES = {'paid', 'cancelled', 'voided', 'refunded'}
                        if not order:
                            if not order_json or not order_json.get('number'):
                                _logger.info('[Webhook TN] order/paid id=%s ignorada: número de orden inválido (%s)', data['id'], order_json and order_json.get('number'))
                            else:
                                _logger.info('[Webhook TN] order/paid id=%s — orden nueva, creando', data['id'])
                                order = request.env['sale.order'].with_company(company_id).sudo().create({
                                    'id_tn': data['id'],
                                    'partner_id': request.env.company.sudo().partner_id.id,
                                    'name': 'Orden TN id: ' + str(data['id']),
                                })
                                try:
                                    order.sudo().with_company(company_id).create_order_from_tn()
                                    _logger.info('[Webhook TN] order/paid id=%s — orden %s procesada (state=%s, missing_products=%s)', data['id'], order.name, order.state, order.tn_has_missing_products)
                                except Exception as e:
                                    _logger.error('[Webhook TN] order/paid id=%s — error en create_order_from_tn: %s', data['id'], str(e), exc_info=True)
                                else:
                                    if order.state == 'draft' and not order.tn_has_missing_products and order_json.get('payment_status') not in _TN_TERMINAL_STATUSES:
                                        order.sudo()._tn_mark_for_payment_polling(order_json)
                        elif order.state == 'draft':
                            _logger.info('[Webhook TN] order/paid id=%s — orden %s en borrador, confirmando', data['id'], order.name)
                            try:
                                order.sudo()._tn_refresh_order_json(order_json)
                                order.sudo().with_company(company_id)._confirm_from_tn_paid()
                                _logger.info('[Webhook TN] order/paid id=%s — orden %s post-confirm (state=%s, missing_products=%s)', data['id'], order.name, order.state, order.tn_has_missing_products)
                                if not order.tn_has_missing_products:
                                    paid_status = (order_json.get('payment_status') or '') if order_json else ''
                                    if paid_status == 'paid':
                                        _logger.info('[Webhook TN] order/paid id=%s — aplicando config de pago', data['id'])
                                        order.sudo().with_company(company_id)._tn_apply_payment_config()
                                    elif paid_status not in _TN_TERMINAL_STATUSES and order_json:
                                        _logger.info('[Webhook TN] order/paid id=%s — marcando para polling (payment_status=%s)', data['id'], paid_status)
                                        order.sudo()._tn_mark_for_payment_polling(order_json)
                            except Exception as e:
                                _logger.error('[Webhook TN] order/paid id=%s — error procesando orden en borrador %s: %s', data['id'], order.name, str(e), exc_info=True)
                        else:
                            _logger.info('[Webhook TN] order/paid id=%s — orden %s ya confirmada (state=%s)', data['id'], order.name, order.state)
                            if order_json:
                                order.sudo()._tn_refresh_order_json(order_json)
                            order.sudo().message_post(body=_("Webhook order/paid recibido. La orden ya estaba confirmada (state=%s).") % order.state)
                        exitoso = True

                    # order/cancelled: registra el webhook y delega lógica al modelo
                    elif webhook.event == 'order/cancelled':
                        _logger.info('[Webhook TN] order/cancelled id=%s', data['id'])
                        order = request.env['sale.order'].sudo().search([
                            ('id_tn', '=', data['id'])
                        ], limit=1)
                        order_json = self._fetch_order_json_tn(company_id, data['id'])
                        if order_json and webhook_received_id:
                            request.env['webhook.tn.received'].sudo().browse(webhook_received_id).write({
                                'json_tn': json.dumps(order_json, ensure_ascii=False),
                            })
                            request.env.cr.commit()
                        if order:
                            order.sudo().with_company(company_id)._tn_handle_order_cancelled(order_json)
                        else:
                            _logger.info('[Webhook TN] order/cancelled id=%s — no existe en Odoo, sin acción', data['id'])
                        exitoso = True

                    # order/updated: se dispara ante cualquier cambio en TN (dirección, notas, estado...).
                    # Solo se consulta la API si algún módulo declara interés en esa orden.
                    elif webhook.event == 'order/updated':
                        order = request.env['sale.order'].sudo().search([
                            ('id_tn', '=', data['id'])
                        ], limit=1)
                        if order and order._tn_wants_order_updated():
                            _logger.info('[Webhook TN] order/updated id=%s — procesando orden %s', data['id'], order.name)
                            order_json = self._fetch_order_json_tn(company_id, data['id'])
                            if order_json and webhook_received_id:
                                request.env['webhook.tn.received'].sudo().browse(webhook_received_id).write({
                                    'json_tn': json.dumps(order_json, ensure_ascii=False),
                                })
                                request.env.cr.commit()
                            order.sudo().with_company(company_id)._tn_handle_order_updated(order_json)
                        exitoso = True

                if exitoso:
                    return request.make_response(
                        json.dumps({"mensaje": "Operación exitosa"}),
                        headers={'Content-Type': 'application/json'},
                        status=200
                    )
                else:
                    return request.make_response(
                        json.dumps({"mensaje": "Operación no encontrada"}),
                        headers={'Content-Type': 'application/json'},
                        status=404
                    )
        except Exception as e:
            _logger.error(
                '[Webhook TN] Error no controlado procesando evento=%s id=%s: %s',
                data.get('event', '?'), data.get('id', '?'), str(e), exc_info=True,
            )
            return request.make_response(
                json.dumps({"mensaje": "Error al procesar la solicitud"}),
                headers={'Content-Type': 'application/json'},
                status=500
            )
        finally:
            # Commit primero para persistir cambios válidos pendientes (team_id, user_id,
            # conciliación, etc.) que aún no fueron commiteados. Solo si el commit falla
            # (transacción en estado ABORTED por error de BD) hacemos rollback para limpiar.
            try:
                request.env.cr.commit()
            except Exception:
                try:
                    request.env.cr.rollback()
                except Exception:
                    pass
            try:
                request.env['ir.config_parameter'].sudo().set_param(lock_name, 'Disponible')
                request.env.cr.commit()
            except Exception as release_err:
                _logger.error('[Webhook TN] No se pudo liberar el lock webhook_processing: %s', release_err)
