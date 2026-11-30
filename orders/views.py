import csv
import json
import logging
import os
import re
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
import requests
from django.contrib import messages
from django.contrib.admin.views.decorators import staff_member_required
from django.core.files.storage import default_storage
from django.db import transaction as db_transaction
from django.db.models import Q, Sum
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST
from dotenv import load_dotenv
from .forms import PendingOrderForm
from .models import DeliveredOrder, PendingOrder, Transaction, UserProfile
from .utils import login_required_message, paginate_queryset, validate_size

logger = logging.getLogger(__name__)
load_dotenv()

WHATSAPP_ACCESS_TOKEN = os.getenv('WHATSAPP_ACCESS_TOKEN')
WHATSAPP_PHONE_NUMBER_ID = os.getenv('WHATSAPP_NUMBER_ID')
DEFAULT_DEALER_PHONE = '917982405815'
PIN_TO_PHONE = {
    'Jagdamba 766015': '919437367463',
    'Wholesale 492001': '919078979263',
    'Pansari 767001': '919078979263',
    'Delhi 110091': '917015194057',
    '416118 / 416115': '918237084370',
    '274305 / 274306': '918181070148',
}

PENDING_EXTRA_PINS = {
    'sumeet2796': ['Jagdamba 766015', 'Wholesale 492001', 'Pansari 767001'],
    'mhetarashu': ['416118 / 416115'],
    'kr.somesh007': ['Delhi 110091'],
    'mohitnigam0778': ['274305 / 274306'],
}
DELIVERED_EXTRA_PINS = {
    'sumeet2796': ['Jagdamba 766015', 'Wholesale 492001'],
}

INVOICE_BASE_URL = 'https://zuhirawsoerfaijwzsuf.supabase.co/storage/v1/object/public/creditrade/'
TRACKMATCH_URL = 'https://trackmatch-production.up.railway.app/api/'
TRACKMATCH_DATE_FORMAT = '%b %d, %Y %I:%M:%S %p'


def _is_htmx(request):
    return request.headers.get('HX-Request') == 'true'


def _template(request, name):
    """Full template name -> its HTMX partial when the request comes from HTMX."""
    return f'partials/{name}' if _is_htmx(request) else name


def _scoped(model, request, extra_pins):
    qs = model.objects.all()
    user = request.user
    if not user.is_staff:
        cond = Q(user_profile=user.userprofile)
        pins = extra_pins.get(user.username)
        if pins:
            cond |= Q(pin__in=pins)
        qs = qs.filter(cond)
    return qs.order_by('-id')


def _pending_orders_queryset(request):
    return _scoped(PendingOrder, request, PENDING_EXTRA_PINS)


def _delivered_orders_queryset(request):
    return _scoped(DeliveredOrder, request, DELIVERED_EXTRA_PINS)


def _user_scope(request):
    return {} if request.user.is_staff else {'user_profile': request.user.userprofile}


def _render_pending_partial(request, toast_message=None, toast_type='success'):
    response = render(request, 'partials/orders/pending.html', {
        'pending_orders': _pending_orders_queryset(request),
        'is_staff': request.user.is_staff,
    })
    response['HX-Push-Url'] = reverse('pending')
    if toast_message:
        response['HX-Trigger'] = json.dumps({
            'showToast': {'message': toast_message, 'type': toast_type}
        })
    return response


def _render_form(request, form):
    return render(request, _template(request, 'orders/delivery_form.html'), {'form': form})


@login_required_message
def dashboard(request):
    scope = _user_scope(request)
    delivered = DeliveredOrder.objects.filter(**scope)
    pending = PendingOrder.objects.filter(**scope)
    if request.user.is_staff:
        amount_due = UserProfile.objects.aggregate(Sum('amount_due'))['amount_due__sum'] or Decimal('0.00')
    else:
        amount_due = request.user.userprofile.amount_due

    return render(request, _template(request, 'orders/dashboard.html'), {
        'recent_orders': delivered.order_by('-id')[:6],
        'amount_due': amount_due,
        'delivered_today_count': delivered.filter(date=timezone.now().date()).count(),
        'lifetime_orders_count': delivered.count(),
        'recent_transactions': Transaction.objects.filter(**scope).order_by('-date', '-id')[:5],
        'pending_orders': pending.order_by('-id')[:6],
        'pending_orders_count': pending.count(),
    })


@login_required_message
def dashboard_transactions(request):
    transactions = Transaction.objects.filter(**_user_scope(request)).order_by('-date', '-id')[:100]
    return render(request, 'partials/orders/payment_transactions.html', {'transactions': transactions})


def _notify_dealer(order):
    to_number = PIN_TO_PHONE.get(order.pin, DEFAULT_DEALER_PHONE)
    body = (
        f"{order.name}\n{order.tracking}\nOTP: {order.otp}\nOBD: {order.obd}\n"
        f"{order.model or 'N/A'}\nPin: {order.pin}"
    )
    payload = {
        "messaging_product": "whatsapp",
        "to": to_number,
        "type": "text",
        "text": {"body": body},
    }
    try:
        logger.debug("Sending WhatsApp to %s", to_number)
        response = requests.post(
            f"https://graph.facebook.com/v19.0/{WHATSAPP_PHONE_NUMBER_ID}/messages",
            headers={"Authorization": f"Bearer {WHATSAPP_ACCESS_TOKEN}"},
            json=payload,
            timeout=10,
        )
        if response.status_code == 200:
            logger.debug("WhatsApp sent to %s", to_number)
        else:
            logger.warning("WhatsApp failed to %s status=%s", to_number, response.status_code)
    except requests.exceptions.RequestException as e:
        logger.error("WhatsApp error to %s: %s", to_number, e)


@login_required_message
def handle_form_submission(request, instance=None):
    form = PendingOrderForm(request.POST, instance=instance)
    if not form.is_valid():
        if not _is_htmx(request):
            messages.error(request, "Failed to submit. Please check your input")
        return _render_form(request, form)

    order = form.save(commit=False)
    if instance is None:
        order.user_profile = request.user.userprofile
    order.save()
    _notify_dealer(order)

    if _is_htmx(request):
        return _render_pending_partial(request, 'Form Submitted')
    messages.success(request, "Form Submitted")
    return redirect('pending')


@login_required_message
def delivery_form_view(request):
    if request.method == 'POST':
        return handle_form_submission(request)
    return _render_form(request, PendingOrderForm())


@login_required_message
def pending_orders_view(request):
    return render(request, _template(request, 'orders/pending.html'), {
        'pending_orders': _pending_orders_queryset(request),
        'is_staff': request.user.is_staff,
    })


@login_required_message
def delete_entry(request, id):
    entry = get_object_or_404(_pending_orders_queryset(request), id=id)
    entry.delete()

    if _is_htmx(request):
        return _render_pending_partial(request, 'Order Deleted')

    messages.success(request, "Order Deleted")
    return redirect('pending')


@login_required_message
def edit_entry(request, id):
    entry = get_object_or_404(_pending_orders_queryset(request), pk=id)
    if request.method == 'POST':
        return handle_form_submission(request, instance=entry)
    return _render_form(request, PendingOrderForm(instance=entry))


@login_required_message
def delivered_orders_view(request):
    delivered_orders = _delivered_orders_queryset(request)

    query = request.GET.get('q')
    if query:
        delivered_orders = delivered_orders.filter(
            Q(name__istartswith=query) |
            Q(model__icontains=query) |
            Q(pin__icontains=query) |
            Q(tracking__icontains=query)
        )

    delivered_page, num_pages = paginate_queryset(delivered_orders, request.GET.get('page'), per_page=50)

    if _is_htmx(request) and request.headers.get('HX-Target', '') == 'delivered-results':
        template = 'partials/orders/delivered_results.html'
    else:
        template = _template(request, 'orders/delivered.html')
    return render(request, template, {
        'delivered_orders': delivered_page,
        'num_pages': num_pages,
        'query': query or '',
    })


@login_required_message
def upload_invoice(request):
    if request.method == 'POST':
        order_id = request.POST.get('order_id')
        order = get_object_or_404(_delivered_orders_queryset(request), pk=order_id)
        invoice = request.FILES.get('invoice')
        if not validate_size(invoice, request):
            return redirect('delivered')
        extension = os.path.splitext(invoice.name)[1]
        path = os.path.join(
            re.sub(r'[ /]+', '_', order.pin.lower()),
            f"{order.name.replace(' ', '_')}_{order_id}{extension}",
        )
        order.invoice.name = default_storage.save(path, invoice)
        order.save()
        messages.success(request, "Invoice Uploaded")
    return redirect('delivered')


@login_required_message
def remove_invoice(request):
    if request.method == 'POST':
        order = get_object_or_404(_delivered_orders_queryset(request), id=request.POST.get('order_id'))
        if order.invoice:
            try:
                default_storage.delete(order.invoice.name)
                order.invoice = None
                order.save()
                messages.success(request, 'Invoice Removed')
            except Exception as e:
                messages.error(request, f'Error deleting invoice: {e}')
        else:
            messages.error(request, 'No invoice found to remove')
    return redirect('delivered')


@login_required_message
def view_invoice(request, order_id):
    order = get_object_or_404(_delivered_orders_queryset(request), id=order_id)
    if not order.invoice:
        messages.error(request, "Invoice not found")
        return redirect('delivered')
    return redirect(f'{INVOICE_BASE_URL}{order.invoice.name}')


def _parse_trackmatch_date(raw):
    """Returns (datetime or None, display string)."""
    try:
        dt = datetime.strptime(raw, TRACKMATCH_DATE_FORMAT)
        return dt, dt.strftime("%d %b")
    except ValueError:
        return None, raw


@staff_member_required
def trackmatch(request):
    template = _template(request, 'orders/trackmatch.html')
    try:
        response = requests.get(TRACKMATCH_URL, timeout=30)
        response.raise_for_status()
        scraped_data = response.json().get('data', [])
        scraped_by_tracking = {item['tracking']: item for item in scraped_data}

        table_data = []
        for order in PendingOrder.objects.filter(pin="Delhi 110091", status='Pending').order_by('-id'):
            row = {'tracking': order.tracking, 'name': order.name, 'model': order.model or "N/A"}
            item = scraped_by_tracking.get(order.tracking)
            if item:
                row.update(
                    match=True,
                    date=_parse_trackmatch_date(item['date'])[1],
                    product_name=item['product_name'],
                    price=item['price'],
                )
            else:
                row.update(match=False, date="-")
            table_data.append(row)

        existing_trackings = set(PendingOrder.objects.values_list('tracking', flat=True))
        cutoff = datetime.now() - timedelta(days=5)
        missing_data = []
        for item in scraped_data:
            if item['tracking'] in existing_trackings:
                continue
            dt, date = _parse_trackmatch_date(item['date'])
            if dt is None or dt >= cutoff:
                missing_data.append({
                    'date': date,
                    'product_name': item['product_name'],
                    'tracking': item['tracking'],
                    'price': item['price'],
                })

        return render(request, template, {'table_data': table_data, 'missing_data': missing_data})

    except requests.RequestException as e:
        logger.error("API request failed: %s", e, exc_info=True)
        return render(request, template, {'error': 'Failed to fetch data.'})
    except Exception as e:
        logger.error("Trackmatch error: %s", e, exc_info=True)
        return render(request, template, {'error': 'An unexpected error occurred.'})


@login_required_message
def export_pending_orders_csv(request):
    response = HttpResponse(content_type='text/csv')
    response['Content-Disposition'] = 'attachment; filename=pending_orders.csv'
    writer = csv.writer(response)
    writer.writerow(['Name', 'Tracking', 'OTP', 'OBD', 'Model', 'Pin'])
    writer.writerows(
        [o.name, o.tracking, o.otp, o.obd, o.model, o.pin]
        for o in _pending_orders_queryset(request)
    )
    return response


@login_required_message
def export_delivered_orders_csv(request):
    response = HttpResponse(content_type='text/csv')
    response['Content-Disposition'] = 'attachment; filename=delivered_orders.csv'
    writer = csv.writer(response)
    writer.writerow(['User', 'Date', 'Name', 'Model', 'Pin', 'Tracking', 'Return'])
    orders = _delivered_orders_queryset(request).select_related('user_profile')[:100]
    writer.writerows(
        [o.user_profile.name, o.date.strftime('%d %B'), o.name, o.model, o.pin, o.tracking, o.return_amount]
        for o in orders
    )
    return response


# Payments dashboard + bulk entry
BULK_DESCRIPTIONS = ['Bank Transfer', 'UPI', 'CC Payment', 'CDM', 'BULK', 'Order Delivered']
BULK_TYPES = ('credit', 'debit')
BULK_DEFAULT_ROWS = 5
BULK_MAX_ROWS = 200
BULK_MAX_AMOUNT = Decimal('100000000')


def _payments_dashboard_profiles():
    return (
        UserProfile.objects.exclude(amount_due=0)
        .order_by('name')
        .only(
            'id', 'name', 'amount_due',
            'phonepe_name', 'phonepe_number',
            'account_holder_name', 'account_number', 'ifsc_code',
        )
    )


def _normalize_name(value):
    return ' '.join(value.split()).lower()


def _bulk_context(form=None, rows=None, errors=None):
    return {
        'bulk_profiles': UserProfile.objects.exclude(name='').order_by('name').only('id', 'name', 'amount_due'),
        'bulk_form': form or {
            'date': timezone.now().date().isoformat(),
            'type': 'debit',
            'description': 'Bank Transfer',
        },
        'bulk_rows': rows or [{'name': '', 'amount': ''} for _ in range(BULK_DEFAULT_ROWS)],
        'bulk_errors': errors or [],
        'bulk_descriptions': BULK_DESCRIPTIONS,
    }


def _build_name_map():
    """normalized name -> [UserProfile, ...] (list so duplicates can be detected)."""
    name_map = {}
    for profile in UserProfile.objects.exclude(name='').only('id', 'name'):
        name_map.setdefault(_normalize_name(profile.name), []).append(profile)
    return name_map


def _validate_bulk_header(form):
    errors, entry_date = [], None
    try:
        entry_date = datetime.strptime(form['date'], '%Y-%m-%d').date()
    except ValueError:
        errors.append('Date galat hai.')
    if form['type'] not in BULK_TYPES:
        errors.append('Type galat hai.')
    if form['description'] not in BULK_DESCRIPTIONS:
        errors.append('Description galat hai.')
    return entry_date, errors


def _parse_bulk_rows(names, amounts, name_map):
    """Returns (entries, errors); entries = [(UserProfile, Decimal)]."""
    entries, errors = [], []
    for index, (raw_name, raw_amount) in enumerate(zip(names, amounts), start=1):
        name = raw_name.strip()
        amount_text = raw_amount.strip().replace(',', '')
        if not name and not amount_text:
            continue

        matches = name_map.get(_normalize_name(name), [])
        if not matches:
            errors.append(f'Row {index}: "{name}" naam list me nahi mila. Dropdown se chuno.')
            continue
        if len(matches) > 1:
            errors.append(f'Row {index}: "{name}" naam ke {len(matches)} users hain.')
            continue

        try:
            amount = Decimal(amount_text)
            if not amount.is_finite() or amount <= 0 or amount >= BULK_MAX_AMOUNT:
                raise InvalidOperation
            amount = amount.quantize(Decimal('0.01'))
        except InvalidOperation:
            errors.append(f'Row {index}: amount galat hai ("{raw_amount.strip()}").')
            continue

        entries.append((matches[0], amount))
    return entries, errors


@staff_member_required
def payments_dashboard(request):
    context = {'user_profiles': _payments_dashboard_profiles(), **_bulk_context()}
    return render(request, _template(request, 'orders/payments_dashboard.html'), context)


@staff_member_required
@require_POST
def bulk_entry(request):
    is_htmx = _is_htmx(request)
    form = {key: request.POST.get(key, '') for key in ('date', 'type', 'description')}
    names = request.POST.getlist('name')
    amounts = request.POST.getlist('amount')
    rows = [{'name': n, 'amount': a} for n, a in zip(names, amounts)]

    entry_date, errors = _validate_bulk_header(form)
    entries = []
    if len(rows) > BULK_MAX_ROWS:
        errors.append(f'Ek baar me max {BULK_MAX_ROWS} rows allowed hain.')
    else:
        entries, row_errors = _parse_bulk_rows(names, amounts, _build_name_map())
        errors.extend(row_errors)
        if not entries and not errors:
            errors.append('Koi row bhari nahi hai.')

    if errors:
        if is_htmx:
            return render(request, 'partials/orders/bulk_entry_form.html', _bulk_context(form, rows, errors))
        for error in errors:
            messages.error(request, error)
        return redirect('payments_dashboard')
    
    with db_transaction.atomic():
        for profile, amount in entries:
            Transaction.objects.create(
                user_profile=profile,
                date=entry_date,
                amount=amount,
                transaction_type=form['type'],
                description=form['description'],
                auto_created=False,
            )

    total = sum(amount for _, amount in entries)
    logger.info(
        'Bulk entry by %s: %d %s entries, total %s, date %s, description %s',
        request.user.username, len(entries), form['type'], total, entry_date, form['description'],
    )
    messages.success(request, f'{len(entries)} entries saved. Total ₹{total:,.2f}')

    if is_htmx:
        response = HttpResponse(status=200)
        response['HX-Redirect'] = reverse('payments_dashboard')
        return response
    return redirect('payments_dashboard')


@staff_member_required
def user_payment_details(request, user_id):
    return redirect('payments_dashboard')


@staff_member_required
def make_payment(request, user_id):
    user_profile = get_object_or_404(UserProfile, id=user_id)
    if request.method != 'POST':
        return redirect("payments_dashboard")

    Transaction.objects.create(
        user_profile=user_profile,
        date=request.POST.get('date'),
        amount=request.POST.get('amount'),
        transaction_type=request.POST.get('type'),
        description=request.POST.get('description'),
        auto_created=False,
    )
    if not _is_htmx(request):
        return redirect("payments_dashboard")

    user_profile.refresh_from_db()
    response = render(request, "partials/orders/payment_row.html", {"user_profile": user_profile})
    response["HX-Trigger"] = json.dumps({
        "showToast": {"message": "Payment recorded", "type": "success"},
        "closePaymentModal": True,
    })
    return response


@staff_member_required
def transaction_history(request, user_profile_id):
    get_object_or_404(UserProfile, id=user_profile_id)
    transactions = (
        Transaction.objects.filter(user_profile_id=user_profile_id)
        .order_by('-date', '-id')
        .only('id', 'date', 'description', 'amount', 'transaction_type', 'user_profile_id')
    )
    return render(request, 'partials/orders/payment_transactions.html', {'transactions': transactions})


@staff_member_required
def export_payment_details(request):
    response = HttpResponse(content_type='text/csv')
    response['Content-Disposition'] = 'attachment; filename="payment_details.csv"'
    response.write('\ufeff'.encode('utf8'))
    writer = csv.writer(response)
    writer.writerow(['User', 'A/C holder', 'A/C Number', 'IFSC', 'Due'])
    writer.writerows(
        [p.name, p.account_holder_name, p.account_number, p.ifsc_code, p.amount_due]
        for p in UserProfile.objects.filter(amount_due__gt=0)
    )
    return response