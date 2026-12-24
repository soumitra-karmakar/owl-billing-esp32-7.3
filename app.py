"""OWL STORE Ultimate: deployable Flask billing, staff, customer portal, gateway checkout."""
import base64
import csv
import hashlib
import hmac
import io
import os
import re
import secrets
from datetime import datetime, timezone, date, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from functools import wraps
from types import SimpleNamespace
from urllib.parse import quote, urlparse

import qrcode
import requests
from flask import Flask, abort, flash, jsonify, redirect, render_template, request, send_file, session, url_for
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import func, inspect, text
from werkzeug.security import check_password_hash, generate_password_hash
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas

D = Decimal
app = Flask(__name__)
app.config.update(
    SECRET_KEY=os.environ.get('SECRET_KEY', ''),
    SQLALCHEMY_DATABASE_URI=os.environ.get('DATABASE_URL', 'sqlite:///owlstore-ultimate.db').replace('postgres://', 'postgresql+psycopg://', 1).replace('postgresql://', 'postgresql+psycopg://', 1),
    SQLALCHEMY_TRACK_MODIFICATIONS=False,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE='Lax',
    SESSION_COOKIE_SECURE=os.environ.get('COOKIE_SECURE', '1') == '1',
    MAX_CONTENT_LENGTH=1024 * 1024,
)
if not app.config['SECRET_KEY'] or app.config['SECRET_KEY'] == 'change-me':
    raise RuntimeError('Set a strong SECRET_KEY environment variable')
db = SQLAlchemy(app)
UPI_ID = os.environ.get('UPI_ID', 'owlstore@ybl')
UPI_NAME = os.environ.get('UPI_NAME', 'OWL STORE')
CF_ID = os.environ.get('CASHFREE_CLIENT_ID', '')
CF_SECRET = os.environ.get('CASHFREE_CLIENT_SECRET', '')
CF_ENV = os.environ.get('CASHFREE_ENV', 'sandbox')
CF_BASE = 'https://api.cashfree.com/pg' if CF_ENV == 'production' else 'https://sandbox.cashfree.com/pg'


def now(): return datetime.now(timezone.utc)
def money(v): return D(str(v)).quantize(D('.01'), rounding=ROUND_HALF_UP)
def rupees(v): return f'{money(v):,.2f}'
app.jinja_env.filters['rupees'] = rupees


class User(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(80), unique=True, nullable=False)
    password_hash = db.Column(db.String(255), nullable=False)
    role = db.Column(db.String(20), nullable=False, default='staff')
    active = db.Column(db.Boolean, default=True, nullable=False)
    mobile = db.Column(db.String(20))


class Branch(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), unique=True, nullable=False)

class StaffBranch(db.Model):
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), primary_key=True)
    branch_id = db.Column(db.Integer, db.ForeignKey('branch.id'), nullable=False)

class TerminalPresence(db.Model):
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), primary_key=True)
    seen_at = db.Column(db.DateTime(timezone=True), nullable=False)

class BillBranch(db.Model):
    order_id = db.Column(db.Integer, db.ForeignKey('order.id'), primary_key=True)
    branch_id = db.Column(db.Integer, db.ForeignKey('branch.id'), nullable=False)

class TerminalAccess(db.Model):
    __tablename__ = 'terminal_access'
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), unique=True, nullable=False)
    code_hash = db.Column(db.String(255), nullable=False)
    active = db.Column(db.Boolean, nullable=False, default=True)
    failed_attempts = db.Column(db.Integer, nullable=False, default=0)
    locked_until = db.Column(db.DateTime(timezone=True))
    created_at = db.Column(db.DateTime(timezone=True), default=now, nullable=False)


class TerminalTransaction(db.Model):
    __tablename__ = 'terminal_transaction'
    id = db.Column(db.Integer, primary_key=True)
    order_id = db.Column(db.Integer, db.ForeignKey('order.id'), unique=True, nullable=False)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    created_at = db.Column(db.DateTime(timezone=True), default=now, nullable=False)


class TerminalDispatch(db.Model):
    """One-time payment instruction for a particular terminal and existing invoice."""
    __tablename__ = 'terminal_dispatch'
    id = db.Column(db.Integer, primary_key=True)
    order_id = db.Column(db.Integer, db.ForeignKey('order.id'), nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False, index=True)
    created_at = db.Column(db.DateTime(timezone=True), default=now, nullable=False)
    expires_at = db.Column(db.DateTime(timezone=True), nullable=False)
    acknowledged_at = db.Column(db.DateTime(timezone=True))


class Product(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(200), nullable=False)
    sku = db.Column(db.String(100), default='')
    price = db.Column(db.Numeric(12, 2), nullable=False)
    stock = db.Column(db.Integer, default=0, nullable=False)
    active = db.Column(db.Boolean, default=True, nullable=False)


class Order(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    order_no = db.Column(db.String(45), unique=True, nullable=False)
    customer = db.Column(db.String(150), nullable=False)
    phone = db.Column(db.String(20), default='')
    email = db.Column(db.String(200), default='')
    subtotal = db.Column(db.Numeric(12, 2), nullable=False)
    discount = db.Column(db.Numeric(12, 2), default=0)
    tax_rate = db.Column(db.Numeric(6, 2), default=0)
    tax = db.Column(db.Numeric(12, 2), default=0)
    total = db.Column(db.Numeric(12, 2), nullable=False)
    status = db.Column(db.String(30), default='PENDING', nullable=False)
    payment_ref = db.Column(db.String(120), default='')
    payment_reported_at = db.Column(db.DateTime(timezone=True))
    rejection_reason = db.Column(db.String(300), default='')
    public_token = db.Column(db.String(90), unique=True, nullable=False)
    gateway_order_id = db.Column(db.String(90), unique=True)
    created_at = db.Column(db.DateTime(timezone=True), default=now, nullable=False)
    items = db.relationship('OrderItem', backref='order', cascade='all, delete-orphan', lazy='select')
    deleted_at = db.Column(db.DateTime(timezone=True), nullable=True)
    deleted_by = db.Column(db.String(100), nullable=True)
    parent_order_id = db.Column(db.Integer, db.ForeignKey('order.id'), nullable=True, index=True)
    installment_number = db.Column(db.Integer, nullable=True)
    due_date = db.Column(db.Date, nullable=True)
    emi_months = db.Column(db.Integer, nullable=True)
    installments = db.relationship('Order', backref=db.backref('parent_order', remote_side='Order.id'), lazy='select')


class EMIForeclosure(db.Model):
    __tablename__ = 'emi_foreclosure'
    id = db.Column(db.Integer, primary_key=True)
    parent_order_id = db.Column(db.Integer, db.ForeignKey('order.id'), nullable=False, index=True)
    gateway_order_id = db.Column(db.String(90), unique=True, nullable=False)
    amount = db.Column(db.Numeric(12, 2), nullable=False)
    status = db.Column(db.String(20), nullable=False, default='PENDING')
    payment_ref = db.Column(db.String(120))
    created_at = db.Column(db.DateTime(timezone=True), default=now, nullable=False)


def emi_children(parent_id):
    return Order.query.filter_by(parent_order_id=parent_id, deleted_at=None).order_by(Order.installment_number).all()


def current_emi(parent_id):
    return next((x for x in emi_children(parent_id) if x.status != 'PAID'), None)


def enforce_emi_payment(order):
    if order.parent_order_id is None: return
    parent = db.session.get(Order, order.parent_order_id)
    if not parent or parent.deleted_at or parent.status != 'EMI_PLAN':
        abort(409, 'This EMI plan is not accepting installment payments')
    if EMIForeclosure.query.filter_by(parent_order_id=parent.id, status='PENDING').first():
        abort(409, 'Foreclosure payment is in progress; contact the store')
    if current_emi(parent.id) != order:
        abort(409, 'Pay the earliest outstanding installment first')


class OrderItem(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    order_id = db.Column(db.Integer, db.ForeignKey('order.id'), nullable=False)
    product_id = db.Column(db.Integer, nullable=True)
    name = db.Column(db.String(200), nullable=False)
    qty = db.Column(db.Integer, nullable=False)
    price = db.Column(db.Numeric(12, 2), nullable=False)
    line_total = db.Column(db.Numeric(12, 2), nullable=False)


class Audit(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    actor = db.Column(db.String(100), nullable=False)
    action = db.Column(db.String(80), nullable=False)
    order_id = db.Column(db.Integer)
    details = db.Column(db.String(500), default='')
    created_at = db.Column(db.DateTime(timezone=True), default=now)


class WebhookEvent(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    event_key = db.Column(db.String(128), unique=True, nullable=False)
    created_at = db.Column(db.DateTime(timezone=True), default=now)


def log(action, order=None, details='', actor=None):
    if order and action in ('ORDER_CREATED','TERMINAL_BILL_CREATED','MANUAL_PAYMENT_CONFIRMED','GATEWAY_PAYMENT_CONFIRMED'):
        enqueue_billing_sms(order, 'paid' if 'CONFIRMED' in action else 'pending')
    db.session.add(Audit(actor=actor or session.get('username', 'system'), action=action, order_id=order.id if order else None, details=str(details)[:500]))


def csrf_token():
    if '_csrf' not in session: session['_csrf'] = secrets.token_urlsafe(32)
    return session['_csrf']


@app.before_request
def protect_forms():
    if request.method in ('POST', 'PUT', 'PATCH', 'DELETE') and request.endpoint not in ('cashfree_webhook','payu_callback','rfid_device','billing_sms_claim','billing_sms_ack'):
        if not hmac.compare_digest(request.form.get('_csrf', ''), session.get('_csrf', '')) or not session.get('_csrf'):
            abort(400, 'Invalid form token; reload the page and retry')


@app.context_processor
def globals_for_templates():
    return dict(store_name='OWL STORE', upi_id=UPI_ID, csrf_token=csrf_token, is_admin=session.get('role') == 'admin')


def auth(role=None):
    def decorator(fn):
        @wraps(fn)
        def wrapped(*args, **kwargs):
            if not session.get('user_id'): return redirect(url_for('login'))
            user = db.session.get(User, session['user_id'])
            if not user or not user.active:
                session.clear()
                return redirect(url_for('login'))
            if role and user.role != role: abort(403)
            return fn(*args, **kwargs)
        return wrapped
    return decorator


def order_for_token(token):
    return Order.query.filter_by(public_token=token, deleted_at=None).filter(Order.status != 'EMI_PLAN').first_or_404()


def upi_uri(order):
    return f"upi://pay?pa={quote(UPI_ID)}&pn={quote(UPI_NAME)}&am={order.total:.2f}&cu=INR&tn={quote('OWL STORE '+order.order_no)}&tr={quote(order.order_no)}"


@app.get('/')
def home():
    return redirect(url_for('customer_bills'))


@app.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        user = User.query.filter_by(username=request.form.get('username', '').strip()).first()
        if user and user.active and check_password_hash(user.password_hash, request.form.get('password', '')):
            session.clear()
            if otp_enabled(user.role):
                return begin_otp(user.role, user_mobile(user), user.id)
            session.update(user_id=user.id, username=user.username, role=user.role)
            return redirect(url_for('dashboard'))
        flash('Incorrect login details', 'error')
    return render_template('login.html')


@app.post('/logout')
def logout():
    customer = bool(session.get('customer_phone')); session.clear(); return redirect(url_for('customer_login' if customer else 'login'))


@app.get('/dashboard')
@auth()
def dashboard():
    stats = dict(sales=Order.query.filter(Order.deleted_at.is_(None), Order.status != 'EMI_PLAN').count(), revenue=db.session.query(func.coalesce(func.sum(Order.total), 0)).filter(Order.status == 'PAID', Order.deleted_at.is_(None)).scalar(), pending=Order.query.filter(Order.status.in_(['PENDING', 'PAYMENT_REPORTED']), Order.deleted_at.is_(None)).count(), products=Product.query.filter_by(active=True).count())
    return render_template('dashboard.html', stats=stats, orders=Order.query.filter(Order.deleted_at.is_(None), Order.parent_order_id.is_(None)).order_by(Order.id.desc()).limit(8).all())


@app.route('/products', methods=['GET', 'POST'])
@auth()
def products():
    if request.method == 'POST':
        try:
            name = request.form['name'].strip(); price = money(request.form['price']); stock = int(request.form['stock'])
            if not name or price < 0 or stock < 0: raise ValueError()
            db.session.add(Product(name=name, sku=request.form.get('sku', '').strip(), price=price, stock=stock))
            log('PRODUCT_CREATED', details=name); db.session.commit()
            flash('Product created', 'success')
        except (ValueError, InvalidOperation, KeyError):
            db.session.rollback(); flash('Invalid product', 'error')
        return redirect(url_for('products'))
    return render_template('products.html', products=Product.query.filter_by(active=True).order_by(Product.id.desc()).all())


@app.post('/products/<int:product_id>/delete')
@auth('admin')
def delete_product(product_id):
    product = db.get_or_404(Product, product_id); product.active = False
    log('PRODUCT_ARCHIVED', details=product.name); db.session.commit()
    return redirect(url_for('products'))


@app.get('/new-bill')
@auth()
def new_bill(): return render_template('new_bill.html', products=Product.query.filter_by(active=True).order_by(Product.name).all())


@app.post('/create-order')
@auth()
def create_order():
    try:
        customer = request.form.get('customer', '').strip(); phone = request.form.get('phone', '').strip()
        if not re.fullmatch(r'[0-9]{10}', phone): raise ValueError()
        email = request.form.get('email', '').strip()
        if email and not valid_payu_email(email): raise ValueError()
        discount = money(request.form.get('discount', '0')); tax_rate = money(request.form.get('tax_rate', '0'))
        ids = request.form.getlist('product_id[]'); qtys = request.form.getlist('qty[]')
        if not customer or len(customer) > 150 or len(ids) != len(qtys) or not ids or len(ids) > 100 or not (0 <= tax_rate <= 100) or discount < 0: raise ValueError()
        items = []; subtotal = D('0')
        for pid, qty_text in zip(ids, qtys):
            qty = int(qty_text)
            if not 1 <= qty <= 10000: raise ValueError()
            product = db.session.get(Product, int(pid))
            if not product or not product.active: raise ValueError()
            line = money(product.price * qty); subtotal += line
            items.append(OrderItem(product_id=product.id, name=product.name, qty=qty, price=product.price, line_total=line))
        if discount > subtotal: raise ValueError()
        tax = money((subtotal - discount) * tax_rate / 100)
        order = Order(order_no='OWL-'+now().strftime('%y%m%d')+'-'+secrets.token_hex(4).upper(), customer=customer, phone=phone[:20], email=email, subtotal=subtotal, discount=discount, tax_rate=tax_rate, tax=tax, total=subtotal-discount+tax, status='PENDING', public_token=secrets.token_urlsafe(32), items=items)
        emi_months = int(request.form.get('emi_months', '1'))
        if emi_months not in (1, 3, 6, 9, 12, 18, 24, 36): raise ValueError()
        if emi_months > 1 and (order.total <= 0 or order.total < D('0.01') * emi_months): raise ValueError()
        ensure_wallet(phone)
        db.session.add(order); db.session.flush()
        record_bill_branch(order, session['user_id'])
        if emi_months > 1:
            order.status = 'EMI_PLAN'  # Parent is a summary, never payable or counted as revenue.
            order.emi_months = emi_months
            start_text = request.form.get('first_due_date', '').strip()
            first_due = date.fromisoformat(start_text) if start_text else now().date()
            if first_due < now().date(): raise ValueError()
            cents = int((money(order.total) * 100).to_integral_value())
            share, remainder = divmod(cents, emi_months)
            for i in range(emi_months):
                year = first_due.year + (first_due.month - 1 + i) // 12
                month = (first_due.month - 1 + i) % 12 + 1
                from calendar import monthrange
                due = date(year, month, min(first_due.day, monthrange(year, month)[1]))
                part = D(share + (remainder if i == emi_months - 1 else 0)) / 100
                child = Order(order_no=f'{order.order_no}-EMI{i+1:02d}', customer=order.customer, phone=order.phone, email=order.email, subtotal=part, discount=0, tax_rate=0, tax=0, total=part, status='PENDING', public_token=secrets.token_urlsafe(32), parent_order_id=order.id, installment_number=i+1, due_date=due)
                db.session.add(child)
            log('EMI_PLAN_CREATED', order, f'{emi_months} installments')
        else:
            log('ORDER_CREATED', order)
        # Reuse the original bill: assign normal dashboard bills to their creator's terminal.
        # EMI parent orders are summaries; each installment remains governed by EMI rules.
        if emi_months == 1 and session.get('user_id'):
            db.session.add(TerminalTransaction(order_id=order.id, user_id=session['user_id']))
        db.session.commit()
        return redirect(url_for('emi_detail', order_id=order.id) if emi_months > 1 else url_for('checkout', token=order.public_token))
    except (ValueError, InvalidOperation, KeyError, TypeError, OverflowError):
        db.session.rollback(); flash('Enter a valid 10-digit mobile number and check customer, quantities, discount, tax and EMI schedule', 'error')
        return redirect(url_for('new_bill'))


def can_view_bill_details(order):
    if session.get('user_id') or session.get('terminal_user_id'): return True
    phone = session.get('customer_phone')
    return bool(phone and phone == normalize_mobile(order.phone) and (not otp_enabled('customer') or session.get('otp_verified')))

def internal_payment_user():
    uid=session.get('user_id')
    user=db.session.get(User,uid) if uid else None
    if user and user.active and user.role in ('admin','staff'): return True
    uid=session.get('terminal_user_id')
    access=TerminalAccess.query.filter_by(user_id=uid,active=True).first() if uid else None
    user=db.session.get(User,uid) if access else None
    return bool(user and user.active and user.role in ('admin','staff') and session.get('terminal_code_version')==hashlib.sha256(access.code_hash.encode()).hexdigest())

@app.get('/pay/<token>/status')
def public_payment_status(token):
    order=order_for_token(token)
    return jsonify(status=order.status),200,{'Cache-Control':'no-store'}

@app.get('/pay/<token>')
def checkout(token):
    order = order_for_token(token)
    if order.deleted_at or order.status == 'EMI_PLAN': abort(404)
    locked = bool(order.parent_order_id and (not db.session.get(Order, order.parent_order_id) or db.session.get(Order, order.parent_order_id).status != 'EMI_PLAN' or current_emi(order.parent_order_id) != order or EMIForeclosure.query.filter_by(parent_order_id=order.parent_order_id, status='PENDING').first()))
    return render_template('checkout.html', order=order, gateway_enabled='cashfree' in gateway_choices(order), payu_enabled='payu' in gateway_choices(order), locked=locked, private_details=can_view_bill_details(order), internal=internal_payment_user())


def customer_orders(phone):
    return Order.query.filter(Order.phone.in_([phone, phone[3:]]), Order.deleted_at.is_(None), Order.parent_order_id.is_(None)).order_by(Order.created_at.desc())

@app.route('/customer/bills', methods=['GET', 'POST'])
def customer_bills():
    matches = None
    if request.method == 'POST':
        mobile = normalize_mobile(request.form.get('phone', ''))
        if not mobile: flash('Enter a valid Indian mobile number', 'error')
        else:
            matches = customer_orders(mobile).filter(Order.status.in_(['PENDING','PAYMENT_REPORTED','PAYMENT_REJECTED','EMI_PLAN'])).limit(50).all()
    return render_template('public_bills.html', matches=matches)

@app.route('/customer/login', methods=['GET', 'POST'])
def customer_login():
    phone = session.get('customer_phone')
    if phone and otp_enabled('customer') and not session.get('otp_verified'):
        session.clear(); phone = None
    if request.method == 'POST' and not phone:
        mobile = normalize_mobile(request.form.get('phone',''))
        if not mobile: flash('Enter a valid Indian mobile number','error')
        elif otp_enabled('customer'): return begin_otp('customer', mobile)
        else:
            account = db.session.get(CustomerWallet, mobile)
            if account and account.password_hash and check_password_hash(account.password_hash, request.form.get('password','')):
                session.clear(); session['customer_phone'] = mobile
                return redirect(url_for('customer_login'))
            flash('Password login unavailable or incorrect. Contact support.','error')
    wallet = db.session.get(CustomerWallet, phone) if phone else None
    matches = customer_orders(phone).all() if phone else None
    return render_template('customer_bills.html', matches=matches, wallet=wallet, otp_enabled=otp_enabled('customer'))


@app.get('/qr/<token>.png')
def qr_image(token):
    if not internal_payment_user(): abort(403)
    order = order_for_token(token)
    enforce_emi_payment(order)
    img = qrcode.make(upi_uri(order)); out = io.BytesIO(); img.save(out, format='PNG'); out.seek(0)
    return send_file(out, mimetype='image/png')


@app.post('/pay/<token>/report')
def report_payment(token):
    if not internal_payment_user(): abort(403)
    order = order_for_token(token)
    enforce_emi_payment(order)
    ref = request.form.get('payment_ref', '').strip()
    if order.status == 'PAID' or len(ref) < 6 or len(ref) > 100 or not re.fullmatch(r'[A-Za-z0-9_\-/ ]+', ref):
        flash('Enter a valid UPI reference (6–100 characters) for an unpaid order', 'error')
        return redirect(url_for('checkout', token=token))
    order.status = 'PAYMENT_REPORTED'; order.payment_ref = ref; order.payment_reported_at = now(); order.rejection_reason = ''
    log('PAYMENT_REPORTED', order, ref, actor=session.get('username','terminal')); db.session.commit()
    flash('Payment reported; awaiting verification', 'success')
    return redirect(url_for('checkout', token=token))


@app.get('/orders')
@auth()
def orders(): return render_template('orders.html', orders=Order.query.filter(Order.deleted_at.is_(None), Order.parent_order_id.is_(None)).order_by(Order.id.desc()).limit(300).all())


IST = timezone(timedelta(hours=5, minutes=30))

@app.template_filter('bill_date')
def bill_date(value):
    return value.replace(tzinfo=value.tzinfo or timezone.utc).astimezone(IST).date().isoformat()


def report_dates():
    today = now().astimezone(IST).date()
    period = request.args.get('period', 'all')
    ranges = {'today': (today, today), 'yesterday': (today-timedelta(days=1), today-timedelta(days=1)), 'week': (today-timedelta(days=today.weekday()), today), 'month': (today.replace(day=1), today)}
    if period in ranges:
        start, end = ranges[period]
    elif period == 'custom':
        try:
            start = date.fromisoformat(request.args['start'])
            end = date.fromisoformat(request.args['end'])
            if start > end or end == date.max: raise ValueError()
        except (ValueError, KeyError):
            abort(400, 'Choose a valid start and end date')
    else:
        period, start, end = 'all', None, None
    return period, start, end


@app.get('/admin/sales')
@app.get('/admin/bills')
@auth('admin')
def view_bills():
    q = request.args.get('q', '').strip()[:100]
    status = request.args.get('status', '').strip()[:40]
    period, start, end = report_dates()
    query = Order.query.filter(Order.deleted_at.is_(None))
    if start:
        query = query.filter(Order.created_at >= datetime.combine(start, datetime.min.time(), IST).astimezone(timezone.utc), Order.created_at < datetime.combine(end+timedelta(days=1), datetime.min.time(), IST).astimezone(timezone.utc))
    if q:
        query = query.filter(db.or_(Order.order_no.ilike('%'+q+'%'), Order.customer.ilike('%'+q+'%'), Order.phone.ilike('%'+q+'%')))
    if status:
        query = query.filter(Order.status == status)
    sales = query.filter(Order.parent_order_id.is_(None))
    count, total = sales.with_entities(func.count(Order.id), func.coalesce(func.sum(Order.total), 0)).one()
    paid = sales.filter(Order.status == 'PAID').with_entities(func.coalesce(func.sum(Order.total), 0)).scalar()
    unpaid = sales.filter(Order.status.notin_(['PAID','EMI_PLAN','FORECLOSED'])).with_entities(func.coalesce(func.sum(Order.total), 0)).scalar()
    daily = {}
    for created, amount in sales.with_entities(Order.created_at, Order.total).yield_per(500):
        key = bill_date(created)
        n, value = daily.get(key, (0, D('0')))
        daily[key] = (n+1, value+amount)
    page = query.order_by(Order.created_at.desc(), Order.id.desc()).paginate(page=max(1, request.args.get('page', 1, type=int)), per_page=50, error_out=False)
    return render_template('view_bills.html', page=page, q=q, status=status, period=period, start=start.isoformat() if start else '', end=end.isoformat() if end else '', sales_count=count, sales_total=total, paid=paid, unpaid=unpaid, daily=sorted(daily.items(), reverse=True))


@app.post('/orders/<int:order_id>/status')
@auth('admin')
def update_status(order_id):
    order = db.get_or_404(Order, order_id); action = request.form.get('action')
    if order.deleted_at or order.status == 'EMI_PLAN': abort(409)
    if action == 'confirm': enforce_emi_payment(order)
    if action not in ('confirm', 'reject'): abort(400)
    if order.status == 'PAID': abort(409, 'Paid orders cannot be changed using manual approval')
    if order.status not in ('PAYMENT_REPORTED', 'PAYMENT_REJECTED'):
        abort(409, 'Wait for a customer payment report before manual review')
    if action == 'confirm':
        if not request.form.get('verified', '') == 'yes': abort(400, 'Bank verification acknowledgment required')
        order.status = 'PAID'; order.rejection_reason = ''; log('MANUAL_PAYMENT_CONFIRMED', order, order.payment_ref)
    else:
        reason = request.form.get('reason', '').strip()
        if len(reason) < 3 or len(reason) > 300: abort(400, 'Provide a rejection reason')
        order.status = 'PAYMENT_REJECTED'; order.rejection_reason = reason; log('PAYMENT_REJECTED', order, reason)
    db.session.commit(); flash('Payment status updated', 'success')
    return redirect(url_for('orders'))


def bill_share_token(order):
    key=app.secret_key
    if isinstance(key,str): key=key.encode()
    return order.public_token+'.'+hmac.new(key,('bill-share:'+order.public_token).encode(),hashlib.sha256).hexdigest()[:32]

def shared_order(token):
    raw,sep,signature=token.partition('.')
    if not sep: abort(404)
    order=order_for_token(raw)
    if not hmac.compare_digest(bill_share_token(order),token): abort(404)
    return order

def receipt_output(order):
    from receipt import make_receipt
    return make_receipt(order, os.path.join(app.root_path,'static','owl-logo.png'), os.getenv('OWL_PUBLIC_URL','https://owldigital.shop').rstrip('/')+'/b/'+bill_share_token(order))

@app.get('/invoice/<token>')
def invoice(token):
    order=order_for_token(token)
    if not can_view_bill_details(order) and session.get('shared_bill')!=order.public_token: return redirect(url_for('customer_login'))
    return render_digital_bill(order)

def render_digital_bill(order):
    from receipt_preview import preview_pages
    locked = bool(order.parent_order_id and (not db.session.get(Order, order.parent_order_id) or db.session.get(Order, order.parent_order_id).status != 'EMI_PLAN' or current_emi(order.parent_order_id) != order or EMIForeclosure.query.filter_by(parent_order_id=order.parent_order_id, status='PENDING').first()))
    return render_template('invoice.html', order=order, pages=preview_pages(receipt_output(order)), payable=not locked and order.status in ('PENDING','PAYMENT_REJECTED'), locked=locked, share_token=bill_share_token(order))

@app.get('/invoice/<token>.pdf')
def invoice_pdf(token):
    order = order_for_token(token)
    if not can_view_bill_details(order) and session.get('shared_bill')!=order.public_token: return redirect(url_for('customer_login'))
    return send_file(receipt_output(order),mimetype='application/pdf',as_attachment=True,download_name=f'{order.order_no}.pdf')


@app.get('/staff')
@auth('admin')
def staff(): return render_template('staff.html', users=User.query.order_by(User.id).all(), branches=Branch.query.order_by(Branch.name).all(), assignments={a.user_id:a.branch_id for a in StaffBranch.query.all()})


@app.post('/staff')
@auth('admin')
def add_staff():
    username = request.form.get('username', '').strip(); password = request.form.get('password', '')
    if not re.fullmatch(r'[a-zA-Z0-9_.-]{3,50}', username) or len(password) < 12: abort(400, 'Username invalid or password shorter than 12 characters')
    if User.query.filter_by(username=username).first(): abort(409, 'Username exists')
    branch = db.get_or_404(Branch, request.form.get('branch_id', type=int) or 0)
    mobile = normalize_mobile(request.form.get('mobile',''))
    if not mobile: abort(400, 'Valid staff mobile required')
    user = User(username=username, password_hash=generate_password_hash(password), role='staff', mobile=mobile)
    db.session.add(user); db.session.flush()
    db.session.add(StaffBranch(user_id=user.id, branch_id=branch.id))
    log('STAFF_CREATED', details=username); db.session.commit(); return redirect(url_for('staff'))


@app.post('/staff/<int:user_id>/toggle')
@auth('admin')
def toggle_staff(user_id):
    user = db.get_or_404(User, user_id)
    if user.role == 'admin': abort(403)
    user.active = not user.active; log('STAFF_STATUS_CHANGED', details=f'{user.username}: {user.active}'); db.session.commit()
    return redirect(url_for('staff'))


@app.get('/audit')
@auth('admin')
def audit(): return render_template('audit.html', events=Audit.query.order_by(Audit.id.desc()).limit(300).all())


@app.get('/export/orders.csv')
@auth('admin')
def export_orders():
    output = io.StringIO(); writer = csv.writer(output)
    writer.writerow(['Order', 'Customer', 'Phone', 'Total INR', 'Status', 'Reference', 'Created UTC'])
    for o in Order.query.order_by(Order.id.desc()).all(): writer.writerow([o.order_no, o.customer, o.phone, o.total, o.status, o.payment_ref, o.created_at.isoformat()])
    data = io.BytesIO(output.getvalue().encode('utf-8-sig'))
    return send_file(data, mimetype='text/csv', as_attachment=True, download_name='owl-orders.csv')


def cf_headers():
    return {'x-client-id': CF_ID, 'x-client-secret': CF_SECRET, 'x-api-version': '2023-08-01', 'Content-Type': 'application/json'}


@app.post('/pay/<token>/cashfree')
def cashfree_start(token):
    if not (CF_ID and CF_SECRET): abort(503, 'Cashfree not configured')
    order = order_for_token(token)
    order = Order.query.filter_by(id=order.id).with_for_update().one()
    if 'cashfree' not in gateway_choices(order): abort(409, 'Cashfree unavailable or PayU already initiated')
    if order.deleted_at or order.status == 'EMI_PLAN': abort(409)
    enforce_emi_payment(order)
    if order.status == 'PAID': abort(409)
    if order.total <= 0: abort(400)
    if not re.fullmatch(r'\d{10}', order.phone or ''):
        flash('A valid 10-digit customer phone is required for online gateway checkout', 'error')
        return redirect(url_for('checkout', token=token))
    if not order.gateway_order_id:
        order.gateway_order_id = 'owlu_' + str(order.id) + '_' + secrets.token_hex(5)
        db.session.commit()
    # Gateway order ID is stable; repeated calls use Cashfree's existing order where possible.
    payload = {'order_id': order.gateway_order_id, 'order_amount': float(order.total), 'order_currency': 'INR', 'customer_details': {'customer_id': f'owl_{order.id}', 'customer_name': order.customer[:100], 'customer_phone': order.phone}, 'order_meta': {'return_url': url_for('checkout', token=token, _external=True), 'notify_url': url_for('cashfree_webhook', _external=True)}}
    try:
        response = requests.post(CF_BASE+'/orders', headers=cf_headers(), json=payload, timeout=12)
        if response.status_code == 409:
            response = requests.get(CF_BASE+'/orders/'+order.gateway_order_id, headers=cf_headers(), timeout=12)
        response.raise_for_status(); data = response.json()
    except (requests.RequestException, ValueError) as exc:
        # Do not log credentials, request headers, or full API responses.
        if isinstance(exc, requests.HTTPError) and exc.response is not None:
            app.logger.error('Cashfree create order rejected: HTTP %s', exc.response.status_code)
        else:
            app.logger.exception('Cashfree create order failed')
        flash('Payment gateway unavailable; try again later', 'error')
        return redirect(url_for('checkout', token=token))
    payment_session_id = data.get('payment_session_id')
    if not payment_session_id:
        flash('Gateway did not return a payment session', 'error'); return redirect(url_for('checkout', token=token))
    # Normal-dashboard staff initiate checkout on their assigned terminal, not on this device.
    # Public customer checkouts and EMI installments retain their existing Cashfree behavior.
    uid = session.get('user_id')
    tx = TerminalTransaction.query.filter_by(order_id=order.id, user_id=uid).first() if uid else None
    if tx and order.parent_order_id is None:
        # Dispatch only AFTER Cashfree confirms the session exists; never emit phantom jobs.
        # Replace old unacknowledged dispatches for this bill to prevent stale launches.
        TerminalDispatch.query.filter_by(order_id=order.id, acknowledged_at=None).delete()
        db.session.add(TerminalDispatch(order_id=order.id, user_id=uid,
                                        expires_at=now() + timedelta(minutes=10)))
        log('TERMINAL_CASHFREE_DISPATCHED', order)
        db.session.commit()
        return redirect(url_for('dashboard_payment_wait', order_id=order.id))
    return render_template('gateway.html', order=order, payment_session_id=payment_session_id, cf_env=CF_ENV)


def verify_cf_webhook(raw, timestamp, signature):
    expected = base64.b64encode(hmac.new(CF_SECRET.encode(), (timestamp.encode()+raw), hashlib.sha256).digest()).decode()
    return bool(CF_SECRET and timestamp and signature and hmac.compare_digest(expected, signature))


@app.post('/webhooks/cashfree')
@app.post('/cashfree/webhook')
def cashfree_webhook():
    raw = request.get_data()
    if not verify_cf_webhook(raw, request.headers.get('x-webhook-timestamp', ''), request.headers.get('x-webhook-signature', '')): abort(401)
    try: data = request.get_json(force=True)
    except Exception: abort(400)
    info = data.get('data') or {}; order_info = info.get('order') or {}; payment = info.get('payment') or {}
    gateway_id = order_info.get('order_id'); payment_status = payment.get('payment_status')
    if not gateway_id: return jsonify(ok=True)
    order = Order.query.filter_by(gateway_order_id=gateway_id).first()
    if not order:
        foreclosure = EMIForeclosure.query.filter_by(gateway_order_id=gateway_id).first()
        if foreclosure: return handle_foreclosure_webhook(data, foreclosure, order_info, payment)
        return jsonify(ok=True)
    # Cashfree amount must be compared to the original order; never trust a browser redirect.
    try: received = money(payment.get('payment_amount', '-1'))
    except (InvalidOperation, ValueError): received = D('-1')
    if data.get('type') != 'PAYMENT_SUCCESS_WEBHOOK' or payment_status != 'SUCCESS' or received != money(order.total): return jsonify(ok=True)
    if order_info.get('order_currency', 'INR') != 'INR': return jsonify(ok=True)
    event_id = str(payment.get('cf_payment_id') or '')
    if not event_id: return jsonify(ok=True)
    event_key = hashlib.sha256(f'{gateway_id}:{event_id}:SUCCESS'.encode()).hexdigest()
    if WebhookEvent.query.filter_by(event_key=event_key).first(): return jsonify(ok=True)
    db.session.add(WebhookEvent(event_key=event_key))
    if order.status != 'PAID':
        order.status = 'PAID'; order.payment_ref = event_id
        log('GATEWAY_PAYMENT_CONFIRMED', order, event_id, actor='cashfree')
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        app.logger.exception('Cashfree webhook database update failed')
        return jsonify(ok=False), 500
    return jsonify(ok=True)




def handle_foreclosure_webhook(data, foreclosure, order_info, payment):
    if data.get('type') != 'PAYMENT_SUCCESS_WEBHOOK' or payment.get('payment_status') != 'SUCCESS':
        return jsonify(ok=True)
    try: received = money(payment.get('payment_amount', '-1'))
    except (InvalidOperation, ValueError): return jsonify(ok=True)
    if received != money(foreclosure.amount) or order_info.get('order_currency', 'INR') != 'INR':
        return jsonify(ok=True)
    payment_id = str(payment.get('cf_payment_id') or '')
    if not payment_id: return jsonify(ok=True)
    try:
        # Lock parent to serialize against concurrent payment confirmations.
        parent = db.session.query(Order).filter_by(id=foreclosure.parent_order_id).with_for_update().one()
        db.session.refresh(foreclosure)
        if foreclosure.status == 'PAID': return jsonify(ok=True)
        if parent.status != 'EMI_PLAN': return jsonify(ok=True)
        remaining = emi_children(parent.id)
        outstanding = sum((money(x.total) for x in remaining if x.status != 'PAID'), D('0'))
        if outstanding != money(foreclosure.amount):
            app.logger.error('Foreclosure balance mismatch for parent %s', parent.id)
            db.session.rollback(); return jsonify(ok=False), 409
        foreclosure.status = 'PAID'; foreclosure.payment_ref = payment_id
        for installment in remaining:
            if installment.status != 'PAID': installment.status = 'SETTLED_FORECLOSURE'
        parent.status = 'FORECLOSED'
        log('EMI_FORECLOSED', parent, 'Verified Cashfree foreclosure payment', actor='cashfree')
        db.session.commit()
    except Exception:
        db.session.rollback(); app.logger.exception('Foreclosure webhook failed')
        return jsonify(ok=False), 500
    return jsonify(ok=True)


@app.post('/emi/<int:order_id>/foreclose')
@auth('admin')
def start_foreclosure(order_id):
    if not (CF_ID and CF_SECRET): abort(503, 'Cashfree not configured')
    parent = db.get_or_404(Order, order_id)
    if parent.status != 'EMI_PLAN' or parent.deleted_at: abort(409)
    existing = EMIForeclosure.query.filter_by(parent_order_id=parent.id, status='PENDING').first()
    if existing:
        flash('A foreclosure payment is already pending. Resolve it before starting another.', 'error')
        return redirect(url_for('emi_detail', order_id=parent.id))
    parts = emi_children(parent.id)
    if any(x.status == 'PAYMENT_REPORTED' for x in parts):
        abort(409, 'Verify or reject manually reported payments before foreclosure')
    if any(db.session.get(PayUAttempt,x.id) for x in parts if x.status != 'PAID'): abort(409, 'Reconcile PayU installment before foreclosure')
    amount = sum((money(x.total) for x in parts if x.status != 'PAID'), D('0'))
    if amount <= 0: abort(409)
    gateway_id = 'owlfc_' + str(parent.id) + '_' + secrets.token_hex(5)
    record = EMIForeclosure(parent_order_id=parent.id, gateway_order_id=gateway_id, amount=amount)
    db.session.add(record); db.session.commit()
    payload = {'order_id': gateway_id, 'order_amount': float(amount), 'order_currency': 'INR',
        'customer_details': {'customer_id': f'owl_{parent.id}', 'customer_name': parent.customer[:100], 'customer_phone': parent.phone},
        'order_meta': {'return_url': url_for('emi_detail', order_id=parent.id, _external=True), 'notify_url': url_for('cashfree_webhook', _external=True)}}
    try:
        response = requests.post(CF_BASE+'/orders', headers=cf_headers(), json=payload, timeout=12)
        response.raise_for_status(); data = response.json()
    except (requests.RequestException, ValueError):
        app.logger.exception('Cashfree foreclosure order creation failed')
        flash('Could not create foreclosure payment; contact admin to reconcile before retrying.', 'error')
        return redirect(url_for('emi_detail', order_id=parent.id))
    if not data.get('payment_session_id'):
        flash('Cashfree session missing; reconcile before retrying', 'error')
        return redirect(url_for('emi_detail', order_id=parent.id))
    return render_template('gateway.html', order=parent, payment_session_id=data['payment_session_id'], cf_env=CF_ENV)


def foreclosure_checkout_session(foreclosure, parent):
    """Retrieve an existing Cashfree session, or create it for this recorded request.

    Never create a second gateway order when the status of the first is unknown.
    """
    if not (CF_ID and CF_SECRET): abort(503, 'Cashfree is not configured')
    payload = {
        'order_id': foreclosure.gateway_order_id,
        'order_amount': float(money(foreclosure.amount)),
        'order_currency': 'INR',
        'customer_details': {
            'customer_id': f'owl_{parent.id}',
            'customer_name': parent.customer[:100],
            'customer_phone': parent.phone,
        },
        'order_meta': {
            'return_url': url_for('customer_emi', token=parent.public_token, _external=True),
            'notify_url': url_for('cashfree_webhook', _external=True),
        },
    }
    response = requests.get(CF_BASE + '/orders/' + foreclosure.gateway_order_id,
                            headers=cf_headers(), timeout=12)
    if response.status_code == 404:
        response = requests.post(CF_BASE + '/orders', headers=cf_headers(),
                                 json=payload, timeout=12)
        if response.status_code == 409:
            response = requests.get(CF_BASE + '/orders/' + foreclosure.gateway_order_id,
                                    headers=cf_headers(), timeout=12)
    response.raise_for_status()
    data = response.json()
    # If Cashfree already considers the order paid, wait for reconciliation/webhook.
    if data.get('order_status') == 'PAID':
        abort(409, 'Payment is being verified. Please refresh the EMI plan shortly.')
    payment_session_id = data.get('payment_session_id')
    if not payment_session_id: abort(503, 'Gateway session unavailable; contact the store')
    return payment_session_id


@app.post('/customer/emi/<token>/foreclose')
def customer_start_foreclosure(token):
    """Token-authorized customer action; CSRF applies through protect_forms."""
    parent = Order.query.filter_by(public_token=token, parent_order_id=None,
                                   deleted_at=None).first_or_404()
    if parent.status != 'EMI_PLAN': abort(409, 'This plan is not active')
    if not re.fullmatch(r'\d{10}', parent.phone or ''):
        abort(409, 'A valid customer phone is required for Cashfree checkout')
    # Serialize initiation for this parent across concurrent workers.
    try:
        parent = db.session.query(Order).filter_by(id=parent.id).with_for_update().one()
        if parent.status != 'EMI_PLAN' or parent.deleted_at: abort(409)
        parts = emi_children(parent.id)
        if not parts or any(x.status == 'PAYMENT_REPORTED' for x in parts):
            abort(409, 'A reported payment needs verification before foreclosure')
        # An existing installment checkout may already be paid but awaiting webhook.
        # Require reconciliation of its gateway status before starting foreclosure.
        outstanding = [x for x in parts if x.status != 'PAID']
        if any(x.gateway_order_id or db.session.get(PayUAttempt,x.id) for x in outstanding):
            abort(409, 'An installment gateway payment must be reconciled before foreclosure')
        amount = sum((money(x.total) for x in outstanding), D('0'))
        if amount <= 0: abort(409, 'No outstanding installments')
        record = EMIForeclosure.query.filter_by(parent_order_id=parent.id, status='PENDING').first()
        if record is None:
            record = EMIForeclosure(parent_order_id=parent.id,
                gateway_order_id='owlfc_' + str(parent.id) + '_' + secrets.token_hex(5),
                amount=amount)
            db.session.add(record)
            db.session.commit()
        else:
            if money(record.amount) != amount:
                abort(409, 'Pending foreclosure amount differs; contact OWL STORE')
            db.session.commit()
    except Exception:
        db.session.rollback()
        raise
    try:
        payment_session_id = foreclosure_checkout_session(record, parent)
    except (requests.RequestException, ValueError):
        app.logger.exception('Customer foreclosure Cashfree session failed')
        flash('Unable to start foreclosure checkout. Try again later or contact OWL STORE.', 'error')
        return redirect(url_for('customer_emi', token=token))
    display_order = SimpleNamespace(order_no=parent.order_no + ' · Full EMI settlement', total=record.amount)
    return render_template('gateway.html', order=display_order,
                           payment_session_id=payment_session_id, cf_env=CF_ENV)


@app.get('/customer/emi/<token>')
def customer_emi(token):
    parent = Order.query.filter_by(public_token=token, deleted_at=None, parent_order_id=None).first_or_404()
    if parent.status not in ('EMI_PLAN', 'FORECLOSED'): abort(404)
    parts = emi_children(parent.id)
    paid = sum((money(x.total) for x in parts if x.status == 'PAID'), D('0'))
    pending = EMIForeclosure.query.filter_by(parent_order_id=parent.id, status='PENDING').first()
    return render_template('customer_emi.html', parent=parent, parts=parts, paid=paid, private_details=can_view_bill_details(parent),
                           remaining=sum((money(x.total) for x in parts if x.status != 'PAID'), D('0')),
                           foreclosure=pending,
                           current=current_emi(parent.id) if parent.status == 'EMI_PLAN' and not pending else None)


@app.get('/emi/<int:order_id>')
@auth()
def emi_detail(order_id):
    parent = db.get_or_404(Order, order_id)
    if parent.status not in ('EMI_PLAN', 'FORECLOSED') or parent.deleted_at: abort(404)
    parts = Order.query.filter_by(parent_order_id=parent.id).order_by(Order.installment_number).all()
    paid = sum((money(x.total) for x in parts if x.status == 'PAID'), D('0'))
    return render_template('emi_detail.html', parent=parent, parts=parts, paid=paid, private_details=can_view_bill_details(parent), current=current_emi(parent.id) if parent.status == 'EMI_PLAN' else None, foreclosure=EMIForeclosure.query.filter_by(parent_order_id=parent.id, status='PENDING').first())


@app.get('/emi')
@auth()
def emi_list():
    plans = Order.query.filter(Order.status.in_(['EMI_PLAN', 'FORECLOSED']), Order.deleted_at.is_(None)).order_by(Order.id.desc()).all()
    return render_template('emi_list.html', plans=plans)



@app.post('/orders/<int:order_id>/delete')
@auth('admin')
def delete_bill(order_id):
    order = db.get_or_404(Order, order_id)

    if order.deleted_at is not None:
        abort(409, 'Bill is already in Trash')

    if order.parent_order_id is not None:
        abort(409, 'Delete EMI bills through their parent order')

    if request.form.get('confirm') != order.order_no:
        abort(400, 'Enter the exact bill number')

    # Protect active EMI plans and ongoing payments.
    if order.status == 'EMI_PLAN':
        abort(409, 'Close or settle the EMI plan before archiving')

    if order.status == 'PAYMENT_REPORTED':
        abort(409, 'Verify the reported payment first')

    # Do not archive while a foreclosure is pending.
    if EMIForeclosure.query.filter_by(
        parent_order_id=order.id,
        status='PENDING'
    ).first():
        abort(409, 'Foreclosure payment is pending')

    # Keep installment history attached to the parent.
    for child in order.installments:
        child.deleted_at = now()
        child.deleted_by = str(session.get('user_id'))

    # Archive the bill without changing payment status,
    # gateway references or transaction history.
    order.deleted_at = now()
    order.deleted_by = str(session.get('user_id'))

    log(
        'BILL_SOFT_DELETED',
        order,
        details='Archived by admin; payment records retained'
    )

    db.session.commit()

    flash('Bill moved to Trash. Payment history preserved.', 'success')
    return redirect(url_for('orders'))



@app.get('/trash')
@auth('admin')
def trash():
    deleted = Order.query.filter(Order.deleted_at.isnot(None), Order.parent_order_id.is_(None)).order_by(Order.deleted_at.desc()).all()
    return render_template('trash.html', orders=deleted)


@app.post('/orders/<int:order_id>/restore')
@auth('admin')
def restore_bill(order_id):
    order = db.get_or_404(Order, order_id)
    if not order.deleted_at or order.parent_order_id: abort(409)
    order.deleted_at = None; order.deleted_by = None
    if order.status == 'EMI_PLAN':
        for child in order.installments:
            child.deleted_at = None; child.deleted_by = None
    log('BILL_RESTORED', order)
    db.session.commit()
    flash('Bill restored', 'success')
    return redirect(url_for('trash'))

# Terminal Phase 1: separate code-based authentication, no payment initiation yet.
def terminal_auth(fn):
    @wraps(fn)
    def wrapped(*args, **kwargs):
        uid = session.get('terminal_user_id')
        access = TerminalAccess.query.filter_by(user_id=uid, active=True).first() if uid else None
        user = db.session.get(User, uid) if access else None
        if not user or not user.active or user.role not in ('staff', 'admin') or session.get('terminal_code_version') != hashlib.sha256(access.code_hash.encode()).hexdigest():
            session.pop('terminal_user_id', None)
            return redirect(url_for('terminal_login'))
        return fn(*args, **kwargs)
    return wrapped


@app.route('/terminal', methods=['GET', 'POST'])
def terminal_login():
    if request.method == 'POST':
        username = request.form.get('username', '').strip()
        code = request.form.get('access_code', '')
        user = User.query.filter_by(username=username, active=True).first()
        access = TerminalAccess.query.filter_by(user_id=user.id, active=True).first() if user else None
        locked = False
        if access and access.locked_until:
            until = access.locked_until
            if until.tzinfo is None: until = until.replace(tzinfo=timezone.utc)
            locked = until > now()
        if access and not locked and check_password_hash(access.code_hash, code):
            access.failed_attempts = 0; access.locked_until = None
            if otp_enabled(user.role):
                db.session.commit()
                return begin_otp('terminal', user_mobile(user), user.id)
            session.clear(); session['terminal_user_id'] = user.id; session['terminal_code_version'] = hashlib.sha256(access.code_hash.encode()).hexdigest()
            log('TERMINAL_LOGIN', actor=user.username)
            db.session.commit()
            return redirect(url_for('terminal_dashboard'))
        if access and not locked:
            from datetime import timedelta
            access.failed_attempts += 1
            if access.failed_attempts >= 5:
                access.locked_until = now() + timedelta(minutes=15)
                access.failed_attempts = 0
            db.session.commit()
        flash('Invalid credentials or temporarily locked access', 'error')
    return render_template('terminal_login.html')


@app.get('/terminal/dashboard')
@terminal_auth
def terminal_dashboard():
    oid = request.args.get('payu_order',type=int)
    paid_order = terminal_order_or_404(oid) if oid else None
    return render_template('terminal_dashboard.html', terminal_user=db.session.get(User, session['terminal_user_id']), paid_order=paid_order if paid_order and paid_order.status=='PAID' else None)


@app.get('/dashboard/payment/<int:order_id>/waiting')
@auth()
def dashboard_payment_wait(order_id):
    tx = TerminalTransaction.query.filter_by(order_id=order_id, user_id=session['user_id']).first_or_404()
    order = db.get_or_404(Order, tx.order_id)
    if order.deleted_at: abort(404)
    return render_template('dashboard_payment_wait.html', order=order)


@app.get('/dashboard/payment/<int:order_id>/status')
@auth()
def dashboard_payment_status(order_id):
    tx = TerminalTransaction.query.filter_by(order_id=order_id, user_id=session['user_id']).first_or_404()
    order = db.get_or_404(Order, tx.order_id)
    if order.deleted_at: abort(404)
    resp = jsonify(status=order.status, paid=order.status == 'PAID',
                   invoice_url=url_for('invoice', token=order.public_token) if order.status == 'PAID' else None)
    resp.headers['Cache-Control'] = 'no-store'
    return resp


@app.get('/terminal/next-payment')
@terminal_auth
def terminal_next_payment():
    """Deliver only newly initiated Cashfree checkout to the correct staff terminal."""
    uid = session['terminal_user_id']
    dispatch = (db.session.query(TerminalDispatch)
                .join(Order, Order.id == TerminalDispatch.order_id)
                .join(TerminalTransaction, TerminalTransaction.order_id == Order.id)
                .filter(TerminalDispatch.user_id == uid,
                        TerminalTransaction.user_id == uid,
                        TerminalDispatch.acknowledged_at.is_(None),
                        TerminalDispatch.expires_at > now(),
                        Order.deleted_at.is_(None), Order.parent_order_id.is_(None),
                        Order.status.in_(['PENDING','PAYMENT_REJECTED']), db.or_(Order.gateway_order_id.isnot(None), Order.id.in_(db.session.query(PayUAttempt.order_id))))
                .order_by(TerminalDispatch.id.asc()).first())
    response = jsonify(dispatch_id=dispatch.id if dispatch else None,
                       url=url_for('terminal_gateway', order_id=dispatch.order_id, dispatch_id=dispatch.id) if dispatch else None)
    response.headers['Cache-Control'] = 'no-store'
    return response


@app.get('/terminal/gateway/<int:order_id>')
@terminal_auth
def terminal_gateway(order_id):
    """Reuse Cashfree's existing gateway order; never create a second invoice."""
    order = terminal_order_or_404(order_id)
    if order.parent_order_id is not None or order.status == 'EMI_PLAN': abort(409)
    if order.status == 'PAID': return redirect(url_for('terminal_payment', order_id=order.id))
    if not order.gateway_order_id and not db.session.get(PayUAttempt,order.id): return redirect(url_for('terminal_dashboard'))
    dispatch_id = request.args.get('dispatch_id', type=int)
    dispatch = db.session.get(TerminalDispatch, dispatch_id) if dispatch_id else None
    if (not dispatch or dispatch.order_id != order.id or
            dispatch.user_id != session['terminal_user_id'] or
            dispatch.expires_at.replace(tzinfo=timezone.utc) <= now()):
        abort(403, 'Payment request expired or already used')
    attempt = db.session.get(PayUAttempt,order.id)
    if attempt:
        if request.args.get('format') == 'json':
            return jsonify(payu_url=url_for('terminal_gateway',order_id=order.id,dispatch_id=dispatch.id))
        if dispatch.acknowledged_at: abort(409,'PayU already launched; reconcile before retry')
        dispatch.acknowledged_at=now(); db.session.commit()
        return payu_form(order,attempt)
    if not (CF_ID and CF_SECRET): abort(503, 'Cashfree not configured')
    try:
        response = requests.get(CF_BASE+'/orders/'+quote(order.gateway_order_id, safe=''),
                                headers=cf_headers(), timeout=12)
        response.raise_for_status()
        data = response.json()
    except (requests.RequestException, ValueError):
        app.logger.exception('Terminal could not retrieve Cashfree session')
        abort(503, 'Cashfree session unavailable; retry shortly')
    payment_session_id = data.get('payment_session_id')
    if not payment_session_id: abort(409, 'Cashfree session not ready')
    if dispatch.acknowledged_at is None:
        dispatch.acknowledged_at = now()
        db.session.commit()
    if request.args.get('format') == 'json':
        response = jsonify(payment_session_id=payment_session_id,
                           mode='production' if CF_ENV == 'production' else 'sandbox',
                           order_id=order.id, order_no=order.order_no,
                           amount=str(order.total),
                           status_url=url_for('terminal_payment_status', order_id=order.id))
        response.headers['Cache-Control'] = 'no-store'
        return response
    return render_template('terminal_gateway.html', order=order,
                           payment_session_id=payment_session_id, cf_env=CF_ENV)


@app.post('/terminal/orders/<int:order_id>/claim')
@terminal_auth
def terminal_claim_order(order_id):
    order = db.get_or_404(Order, order_id)
    if order.deleted_at or order.parent_order_id or order.status not in ('PENDING', 'REJECTED', 'PAYMENT_REPORTED'):
        abort(409, 'Bill is not eligible for terminal collection')
    tx = TerminalTransaction.query.filter_by(order_id=order.id).first()
    if tx and tx.user_id != session['terminal_user_id']:
        abort(409, 'Bill is assigned to another staff member')
    if not tx:
        db.session.add(TerminalTransaction(order_id=order.id, user_id=session['terminal_user_id']))
        log('TERMINAL_EXISTING_BILL_CLAIMED', order, actor=db.session.get(User, session['terminal_user_id']).username)
        try:
            db.session.commit()
        except Exception:
            db.session.rollback()
            abort(409, 'Bill was claimed by another terminal')
    return redirect(url_for('terminal_payment', order_id=order.id))


@app.post('/terminal/logout')
def terminal_logout():
    session.clear()
    return redirect(url_for('terminal_login'))


@app.get('/admin/terminal')
@auth('admin')
def terminal_admin():
    staff_users = User.query.filter(User.role.in_(['staff', 'admin'])).order_by(User.username).all()
    access_by_user = {a.user_id: a for a in TerminalAccess.query.all()}
    return render_template('terminal_admin.html', staff_users=staff_users, access_by_user=access_by_user)


@app.post('/admin/terminal/<int:user_id>/rotate')
@auth('admin')
def terminal_rotate(user_id):
    user = db.get_or_404(User, user_id)
    if user.role not in ('staff', 'admin') or not user.active: abort(400)
    code = secrets.token_urlsafe(24)
    access = TerminalAccess.query.filter_by(user_id=user.id).first()
    if not access:
        access = TerminalAccess(user_id=user.id, code_hash=generate_password_hash(code))
        db.session.add(access)
    else:
        access.code_hash = generate_password_hash(code)
        access.active = True
        access.failed_attempts = 0
        access.locked_until = None
    log('TERMINAL_CODE_ROTATED', details=f'user_id={user.id}')
    db.session.commit()
    # Show once; never persist or log the plaintext code.
    return render_template('terminal_code_once.html', staff_user=user, access_code=code)


@app.post('/admin/terminal/<int:user_id>/revoke')
@auth('admin')
def terminal_revoke(user_id):
    access = TerminalAccess.query.filter_by(user_id=user_id).first_or_404()
    access.active = False
    log('TERMINAL_CODE_REVOKED', details=f'user_id={user_id}')
    db.session.commit()
    flash('Terminal code revoked', 'success')
    return redirect(url_for('terminal_admin'))


# Phase 2: terminal orders reuse the existing Cashfree payment and webhook pipeline.
def terminal_order_or_404(order_id):
    tx = TerminalTransaction.query.filter_by(order_id=order_id, user_id=session['terminal_user_id']).first()
    if not tx: abort(404)
    order = db.get_or_404(Order, order_id)
    if order.deleted_at: abort(404)
    return order


@app.get('/terminal/new-bill')
@terminal_auth
def terminal_new_bill():
    products = Product.query.filter_by(active=True).order_by(Product.name).all()
    return render_template('terminal_new_bill.html', products=products)


@app.post('/terminal/create-bill')
@terminal_auth
def terminal_create_bill():
    try:
        customer = request.form.get('customer', '').strip()
        phone = request.form.get('phone', '').strip()
        if not re.fullmatch(r'[0-9]{10}', phone): raise ValueError()
        email = request.form.get('email', '').strip()
        if email and not valid_payu_email(email): raise ValueError()
        discount = money(request.form.get('discount', '0'))
        ids = request.form.getlist('product_id[]')
        qtys = request.form.getlist('qty[]')
        if not customer or len(customer) > 150 or not re.fullmatch(r'\d{10}', phone): raise ValueError()
        if not ids or len(ids) != len(qtys) or len(ids) > 50 or discount < 0: raise ValueError()
        items, subtotal = [], D('0')
        for pid, qty_text in zip(ids, qtys):
            qty = int(qty_text)
            if qty < 1 or qty > 10000: raise ValueError()
            product = db.session.get(Product, int(pid))
            if not product or not product.active: raise ValueError()
            line = money(product.price * qty)
            subtotal += line
            items.append(OrderItem(product_id=product.id, name=product.name, qty=qty, price=product.price, line_total=line))
        if discount >= subtotal: raise ValueError()
        order = Order(order_no='OWL-'+now().strftime('%y%m%d')+'-'+secrets.token_hex(4).upper(),
                      customer=customer, phone=phone, email=email, subtotal=subtotal, discount=discount,
                      tax_rate=0, tax=0, total=money(subtotal-discount), status='PENDING',
                      public_token=secrets.token_urlsafe(32), items=items)
        ensure_wallet(phone)
        db.session.add(order)
        db.session.flush()
        record_bill_branch(order, session['terminal_user_id'])
        db.session.add(TerminalTransaction(order_id=order.id, user_id=session['terminal_user_id']))
        log('TERMINAL_BILL_CREATED', order, actor=db.session.get(User, session['terminal_user_id']).username)
        db.session.commit()
        return redirect(url_for('terminal_payment', order_id=order.id))
    except (ValueError, InvalidOperation, TypeError, OverflowError):
        db.session.rollback()
        flash('Enter valid customer details, a 10-digit phone number, items and discount.', 'error')
        return redirect(url_for('terminal_new_bill'))


@app.get('/terminal/payment/<int:order_id>')
@terminal_auth
def terminal_payment(order_id):
    order = terminal_order_or_404(order_id)
    # Legacy payment URL must never show the old customer-phone/same-device selector.
    # A live dispatch resumes the same Cashfree session instead of creating a bill.
    if order.status != 'PAID':
        dispatch = (TerminalDispatch.query.filter_by(
            order_id=order.id, user_id=session['terminal_user_id'])
            .filter(TerminalDispatch.expires_at > now())
            .order_by(TerminalDispatch.id.desc()).first())
        if dispatch and (order.gateway_order_id or db.session.get(PayUAttempt,order.id)):
            return redirect(url_for('terminal_gateway', order_id=order.id,
                                    dispatch_id=dispatch.id))
    return render_template('terminal_payment.html', order=order)


@app.get('/terminal/payment/<int:order_id>/status')
@terminal_auth
def terminal_payment_status(order_id):
    order = terminal_order_or_404(order_id)
    # Prevent browsers and intermediaries caching a payment status response.
    response = jsonify(status=order.status if order.status in ('PAID','PENDING','PAYMENT_REPORTED','REJECTED') else 'PENDING',
                       paid=order.status == 'PAID', order_no=order.order_no,
                       receipt_url=url_for('terminal_receipt', order_id=order.id) if order.status == 'PAID' else None)
    response.headers['Cache-Control'] = 'no-store'
    return response


@app.get('/terminal/receipt/<int:order_id>')
@terminal_auth
def terminal_receipt(order_id):
    order = terminal_order_or_404(order_id)
    if order.status != 'PAID': abort(409, 'Payment has not been verified')
    return redirect(url_for('invoice', token=order.public_token))


@app.get('/health')
def health():
    try: db.session.execute(db.text('SELECT 1'))
    except Exception: return jsonify(status='error'), 503
    return jsonify(status='ok')


@app.after_request
def security_headers(resp):
    resp.headers['X-Content-Type-Options'] = 'nosniff'
    resp.headers['Referrer-Policy'] = 'no-referrer'
    if request.endpoint in ('invoice','invoice_pdf','sms_bill_link','shared_bill_pdf','sms_pay_link'): resp.headers['X-Robots-Tag']='noindex, nofollow, noarchive'
    resp.headers['X-Frame-Options'] = 'DENY'
    resp.headers['Cache-Control'] = 'no-store' if request.endpoint in ('login', 'checkout', 'orders', 'dashboard','rfid_wait','rfid_settings','rfid_device','owl_otp_device','rfid_browser_status','rfid_status','invoice','invoice_pdf','sms_bill_link','shared_bill_pdf','billing_sms_claim','billing_sms_ack') else 'private'
    return resp


@app.cli.command('init-db')
def init_db_command():
    db.create_all()
    print('Database tables created. Next run flask create-admin.')


@app.cli.command('create-admin')
def create_admin_command():
    username = os.environ.get('ADMIN_USERNAME', '').strip(); password = os.environ.get('ADMIN_PASSWORD', '')
    if not username or len(password) < 12: raise RuntimeError('Set ADMIN_USERNAME and ADMIN_PASSWORD (12+ characters)')
    user = User.query.filter_by(username=username).first()
    if user: raise RuntimeError('User exists; not overwriting password')
    db.session.add(User(username=username, password_hash=generate_password_hash(password), role='admin'))
    db.session.commit(); print('Admin created')


# Enterprise stage 9.1: read-only management views, no schema changes.
@app.get('/admin/enterprise')
@auth('admin')
def enterprise():
    live = Order.query.filter(Order.deleted_at.is_(None), Order.status != 'EMI_PLAN')
    totals = db.session.query(Order.status, func.count(Order.id), func.sum(Order.total)).filter(Order.deleted_at.is_(None), Order.status != 'EMI_PLAN').group_by(Order.status).all()
    terminals = db.session.query(User, TerminalAccess).join(TerminalAccess, User.id == TerminalAccess.user_id).order_by(User.username).all()
    return render_template('enterprise.html', totals=totals, terminals=terminals, recent=live.order_by(Order.id.desc()).limit(12).all(), low_stock=Product.query.filter(Product.active.is_(True), Product.stock <= 5).order_by(Product.stock).limit(20).all())

@app.get('/admin/customers')
@auth('admin')
def enterprise_customers():
    q = request.args.get('q', '').strip()[:100]
    rows = Order.query.filter(Order.deleted_at.is_(None), Order.parent_order_id.is_(None))
    if q:
        rows = rows.filter(db.or_(Order.customer.ilike('%'+q+'%'), Order.phone.ilike('%'+q+'%'), Order.email.ilike('%'+q+'%')))
    return render_template('enterprise_customers.html', rows=rows.order_by(Order.id.desc()).limit(100).all(), q=q)

def record_bill_branch(order, uid):
    assignment = db.session.get(StaffBranch, uid)
    if assignment:
        db.session.add(BillBranch(order_id=order.id, branch_id=assignment.branch_id))

@app.route('/admin/branches', methods=['GET','POST'])
@auth('admin')
def branches():
    if request.method == 'POST':
        name = request.form.get('name','').strip()
        if not name or len(name)>120: abort(400)
        if Branch.query.filter_by(name=name).first():
            flash('Branch already exists', 'error'); return redirect(url_for('branches'))
        db.session.add(Branch(name=name)); log('BRANCH_CREATED', details=name); db.session.commit()
        return redirect(url_for('branches'))
    rows = []
    for b in Branch.query.order_by(Branch.name):
        count = StaffBranch.query.filter_by(branch_id=b.id).count()
        bills = Order.query.join(BillBranch, BillBranch.order_id==Order.id).filter(BillBranch.branch_id==b.id, Order.deleted_at.is_(None)).count()
        rows.append((b,count,bills))
    return render_template('branches.html', rows=rows)

@app.post('/admin/staff/<int:uid>/branch')
@auth('admin')
def assign_branch(uid):
    user = db.get_or_404(User,uid)
    branch = db.get_or_404(Branch,request.form.get('branch_id',type=int) or 0)
    db.session.merge(StaffBranch(user_id=user.id,branch_id=branch.id))
    log('BRANCH_ASSIGNED',details=f'{uid}: {branch.id}'); db.session.commit()
    return redirect(url_for('staff'))

@app.post('/terminal/heartbeat')
@terminal_auth
def terminal_heartbeat():
    db.session.merge(TerminalPresence(user_id=session['terminal_user_id'],seen_at=now()))
    db.session.commit(); return jsonify(ok=True)

@app.get('/admin/terminal/control')
@auth('admin')
def terminal_control():
    rows=[]
    for u,a in db.session.query(User,TerminalAccess).join(TerminalAccess,User.id==TerminalAccess.user_id):
        presence=db.session.get(TerminalPresence,u.id)
        seen=presence.seen_at if presence else None
        if seen and seen.tzinfo is None: seen=seen.replace(tzinfo=timezone.utc)
        state='Disabled' if not u.active or not a.active else ('Online' if seen and now()-seen<timedelta(seconds=45) else 'Offline')
        rows.append((u,a,state,seen))
    return render_template('terminal_control.html',rows=rows)

@app.get('/admin/customers/<int:oid>')
@auth('admin')
def customer_profile(oid):
    anchor=Order.query.filter_by(id=oid,deleted_at=None,parent_order_id=None).first_or_404()
    # Exact phone AND name only; missing phone never merges records.
    query=Order.query.filter_by(deleted_at=None,parent_order_id=None)
    rows=query.filter_by(phone=anchor.phone,customer=anchor.customer).all() if anchor.phone else [anchor]
    payments=[]; foreclosures=[]
    for o in rows:
        payments.extend(emi_children(o.id) if o.status=='EMI_PLAN' else [o])
        foreclosures.extend(EMIForeclosure.query.filter_by(parent_order_id=o.id).all())
    return render_template('customer_profile.html',anchor=anchor,rows=rows,payments=payments,foreclosures=foreclosures)

@app.cli.command('upgrade-enterprise')
def upgrade_enterprise():
    db.create_all()
    with db.engine.begin() as conn:
        if 'mobile' not in {c['name'] for c in inspect(conn).get_columns('user')}:
            conn.execute(text('ALTER TABLE "user" ADD COLUMN mobile VARCHAR(20)'))
    for model in (Branch,StaffBranch,TerminalPresence,BillBranch,GatewayPolicy,PayUAttempt,RFIDChallenge,RFIDCard,RFIDPresence,RFIDPolicy,OTPRequest):
        model.__table__.create(db.engine,checkfirst=True)
    with db.engine.begin() as conn:
        columns = {c['name'] for c in inspect(conn).get_columns(PayUAttempt.__tablename__)}
        for name, size in (('contact_email', 200), ('contact_phone', 20)):
            if name not in columns:
                conn.execute(text(f'ALTER TABLE {PayUAttempt.__tablename__} ADD COLUMN {name} VARCHAR({size})'))
        columns = {c['name'] for c in inspect(conn).get_columns(GatewayPolicy.__tablename__)}
        if 'admin_mode' not in columns:
            conn.execute(text('ALTER TABLE gateway_policy ADD COLUMN admin_mode VARCHAR(20)'))
            conn.execute(text('UPDATE gateway_policy SET admin_mode = mode'))
    print('Enterprise tables ready')

# 9.6: independent PayU transaction records and persistent gateway policy.
PAYU_KEY = os.getenv('PAYU_MERCHANT_KEY', '')
PAYU_SALT = os.getenv('PAYU_MERCHANT_SALT', '')
PAYU_ENV = os.getenv('PAYU_ENV', 'production')
PAYU_CONTACT_EMAIL = os.getenv('PAYU_CONTACT_EMAIL', 'soumitrakarmakar8926@gmail.com').strip()
PAYU_CONTACT_PHONE = os.getenv('PAYU_CONTACT_PHONE', '8240470466').strip()
PAYU_URL = 'https://secure.payu.in/_payment' if PAYU_ENV == 'production' else 'https://test.payu.in/_payment'
PAYU_VERIFY = 'https://info.payu.in/merchant/postservice.php?form=2' if PAYU_ENV == 'production' else 'https://test.payu.in/merchant/postservice.php?form=2'

class GatewayPolicy(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    mode = db.Column(db.String(20), nullable=False, default='both')
    admin_mode = db.Column(db.String(20))
    cashfree = db.Column(db.Boolean, nullable=False, default=True)
    payu = db.Column(db.Boolean, nullable=False, default=True)

class PayUAttempt(db.Model):
    contact_email = db.Column(db.String(200))
    contact_phone = db.Column(db.String(20))
    order_id = db.Column(db.Integer, db.ForeignKey('order.id'), primary_key=True)
    txnid = db.Column(db.String(40), unique=True, nullable=False)
    amount = db.Column(db.Numeric(12,2), nullable=False)
    terminal = db.Column(db.Boolean, nullable=False, default=False)
    payment_id = db.Column(db.String(120))


def gateway_choices(order=None):
    policy = db.session.get(GatewayPolicy, 1)
    choices = []
    if CF_ID and CF_SECRET and (not policy or policy.cashfree): choices.append('cashfree')
    if PAYU_KEY and PAYU_SALT and (not policy or policy.payu): choices.append('payu')
    uid = session.get('user_id')
    user = db.session.get(User, uid) if uid else None
    internal = bool(user and user.active and user.role in ('admin', 'staff'))
    mode = ((policy.admin_mode or policy.mode) if internal else policy.mode) if policy else 'both'
    if mode != 'both': choices = [x for x in choices if x == mode]
    if order:
        if order.gateway_order_id: choices = [x for x in choices if x == 'cashfree']
        if db.session.get(PayUAttempt, order.id): choices = [x for x in choices if x == 'payu']
    return choices

@app.route('/admin/payment-gateways', methods=['GET','POST'])
@auth('admin')
def payment_gateways():
    policy = db.session.get(GatewayPolicy, 1) or GatewayPolicy(id=1, mode='both', cashfree=True, payu=True)
    if request.method == 'POST':
        mode = request.form.get('mode')
        admin_mode = request.form.get('admin_mode')
        if mode not in ('both','cashfree','payu') or admin_mode not in ('both','cashfree','payu'): abort(400)
        policy.admin_mode = admin_mode
        policy.mode = mode
        policy.cashfree = 'cashfree' in request.form
        policy.payu = 'payu' in request.form
        db.session.add(policy); log('GATEWAY_POLICY_UPDATED', details=f'customer={mode}, admin={admin_mode}'); db.session.commit()
        return redirect(url_for('payment_gateways'))
    return render_template('payment_gateways.html', attempts=PayUAttempt.query.order_by(PayUAttempt.order_id.desc()).limit(100).all(), policy=policy, cf_ready=bool(CF_ID and CF_SECRET), payu_ready=bool(PAYU_KEY and PAYU_SALT))


def valid_payu_email(email):
    return len(email) <= 200 and bool(re.fullmatch(r'[^@|\s]+@[^@|\s]+\.[^@|\s]+', email))


def payu_hash(parts):
    return hashlib.sha512('|'.join(parts).encode()).hexdigest()


def payu_form(order, attempt):
    callback = os.getenv('PAYU_PUBLIC_BASE_URL', '').rstrip('/') + '/payu/return'
    if not callback.startswith('https://'): abort(503, 'Configure PAYU_PUBLIC_BASE_URL with your HTTPS domain')
    fields = dict(key=PAYU_KEY, txnid=attempt.txnid, amount=str(money(attempt.amount)), productinfo='OWL STORE invoice', firstname=(order.customer or 'Customer').replace('|',' ')[:60], email=attempt.contact_email or order.email or '', phone=attempt.contact_phone or order.phone, surl=callback, furl=callback)
    if not fields['email'] or '|' in fields['email']: abort(400, 'A valid customer email is required for PayU')
    fields['hash'] = payu_hash([fields[k] for k in ('key','txnid','amount','productinfo','firstname','email')] + ['']*10 + [PAYU_SALT])
    return render_template('payu_checkout.html', fields=fields, target=PAYU_URL)

@app.post('/pay/<token>/payu')
def payu_start(token):
    order = order_for_token(token)
    order = Order.query.filter_by(id=order.id).with_for_update().one()
    if 'payu' not in gateway_choices(order): abort(409, 'PayU unavailable or another gateway already initiated')
    if order.deleted_at or order.status not in ('PENDING','PAYMENT_REJECTED') or order.total <= 0: abort(409)
    enforce_emi_payment(order)
    email = PAYU_CONTACT_EMAIL
    phone = PAYU_CONTACT_PHONE
    if not re.fullmatch(r'[0-9]{10}', phone) or not valid_payu_email(email):
        abort(503, 'PayU merchant contact configuration is invalid')
    if not os.getenv('PAYU_PUBLIC_BASE_URL','').startswith('https://'): abort(503, 'Configure PAYU_PUBLIC_BASE_URL')
    attempt = db.session.get(PayUAttempt, order.id)
    if attempt: abort(409, 'PayU already initiated. Reconcile the existing transaction before retrying.')
    uid = session.get('user_id')
    tx = TerminalTransaction.query.filter_by(order_id=order.id,user_id=uid).first() if uid else None
    attempt = PayUAttempt(contact_email=email, contact_phone=phone, order_id=order.id, txnid='owl'+secrets.token_hex(12), amount=order.total, terminal=bool(tx and not order.parent_order_id))
    db.session.add(attempt)
    if attempt.terminal:
        TerminalDispatch.query.filter_by(order_id=order.id, acknowledged_at=None).delete()
        db.session.add(TerminalDispatch(order_id=order.id,user_id=uid,expires_at=now()+timedelta(minutes=10)))
    log('PAYU_INITIATED',order,attempt.txnid); db.session.commit()
    if attempt.terminal: return redirect(url_for('dashboard_payment_wait',order_id=order.id))
    return payu_form(order,attempt)


def payu_reconcile(txnid):
    attempt = PayUAttempt.query.filter_by(txnid=txnid).first()
    if not attempt: return None
    command = 'verify_payment'
    response = requests.post(PAYU_VERIFY, data=dict(key=PAYU_KEY,command=command,var1=txnid,hash=payu_hash([PAYU_KEY,command,txnid,PAYU_SALT])),timeout=15)
    response.raise_for_status()
    detail = response.json().get('transaction_details',{}).get(txnid,{})
    order = Order.query.filter_by(id=attempt.order_id).with_for_update().one()
    if detail.get('status') == 'success' and detail.get('unmappedstatus') == 'captured' and money(detail.get('amt','-1')) == money(attempt.amount) == money(order.total) and detail.get('mihpayid'):
        pid = str(detail['mihpayid'])
        if not attempt.payment_id:
            attempt.payment_id = pid
            if order.status != 'PAID':
                order.status='PAID'; order.payment_ref=pid
                log('GATEWAY_PAYMENT_CONFIRMED',order,pid,actor='payu')
            else: log('PAYU_DUPLICATE_PAYMENT_REVIEW',order,pid,actor='payu')
        db.session.commit()
    return attempt

@app.post('/payu/return')
@app.post('/webhooks/payu')
def payu_callback():
    data = request.form
    txnid = data.get('txnid','')
    if not PAYU_KEY or not PAYU_SALT or data.get('key') != PAYU_KEY: abort(401)
    # Standard reverse hash: five reserved empty fields, then udf5..udf1.
    parts = [PAYU_SALT,data.get('status','')] + ['']*5 + [data.get('udf'+str(i),'') for i in range(5,0,-1)] + [data.get(k,'') for k in ('email','firstname','productinfo','amount','txnid','key')]
    extra = data.get('additionalCharges') or data.get('additional_charges')
    if extra: parts.insert(0,extra)
    if not hmac.compare_digest(payu_hash(parts),data.get('hash','')): abort(401)
    try: attempt = payu_reconcile(txnid)
    except (requests.RequestException,ValueError,InvalidOperation): abort(503,'Verification unavailable; retry notification')
    if not attempt: abort(404)
    if request.path == '/webhooks/payu': return jsonify(ok=True)
    order = db.session.get(Order,attempt.order_id)
    if attempt.terminal: return redirect(url_for('terminal_dashboard', payu_order=order.id),code=303)
    return redirect(url_for('checkout',token=order.public_token),code=303)

@app.post('/admin/payu/<int:order_id>/verify')
@auth('admin')
def payu_admin_verify(order_id):
    attempt = db.get_or_404(PayUAttempt,order_id)
    try: payu_reconcile(attempt.txnid)
    except (requests.RequestException,ValueError,InvalidOperation): flash('Verification unavailable','error')
    return redirect(url_for('payment_gateways'))

# RFID security extension
class RFIDCard(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    digest = db.Column(db.String(64), unique=True, nullable=False)
    label = db.Column(db.String(80), nullable=False)

class RFIDChallenge(db.Model):
    id = db.Column(db.String(64), primary_key=True)
    user_id = db.Column(db.Integer, nullable=False)
    expires = db.Column(db.BigInteger, nullable=False)
    approved = db.Column(db.Boolean, default=False, nullable=False)
    used = db.Column(db.Boolean, default=False, nullable=False)

class OTPRequest(db.Model):
    id = db.Column(db.String(64), primary_key=True)
    attempts = db.Column(db.Integer, nullable=False, default=0)

def otp_phone():
    value = os.getenv('OWL_OTP_MOBILE','')
    return value if re.fullmatch(r'\+91[6-9][0-9]{9}', value) else ''

def otp_code(cid):
    digest = hmac.new(app.config['SECRET_KEY'].encode(), ('owl-otp:'+cid).encode(), hashlib.sha256).digest()
    return f'{int.from_bytes(digest, "big") % 1000000:06d}'

class RFIDPolicy(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    locked = db.Column(db.Boolean, nullable=False, default=False)
    epoch = db.Column(db.String(64), nullable=False, default='initial')

def rfid_policy():
    return db.session.get(RFIDPolicy,1)

def rfid_enabled(): return False
def rfid_time(): return int(now().timestamp())
def rfid_digest(uid):
    return hmac.new(app.config['SECRET_KEY'].encode(), uid.encode(), hashlib.sha256).hexdigest()
def rfid_uid(value):
    value = str(value).replace(':','').replace(' ','').upper()
    if not re.fullmatch(r'(?:[0-9A-F]{8}|[0-9A-F]{14}|[0-9A-F]{20})', value): abort(400)
    return value

@app.before_request
def rfid_guard():
    if rfid_enabled() and session.get('user_id'):
        user = db.session.get(User, session['user_id'])
        if user and user.role == 'admin' and (not session.get('rfid_verified') or session.get('rfid_epoch') != (rfid_policy().epoch if rfid_policy() else 'initial') or rfid_time()-session.get('rfid_activity',0)>900):
            session.clear()
            return redirect(url_for('login'))

        if user and user.role == 'admin': session['rfid_activity']=rfid_time()

def rfid_begin(user):
    if rfid_policy() and rfid_policy().locked: abort(403,'Administrative lockdown active')
    RFIDChallenge.query.filter(RFIDChallenge.expires < rfid_time()).delete()
    RFIDChallenge.query.filter_by(user_id=user.id,used=False).delete()
    OTPRequest.query.filter(~OTPRequest.id.in_(db.session.query(RFIDChallenge.id))).delete(synchronize_session=False)
    challenge = RFIDChallenge(id=secrets.token_hex(32),user_id=user.id,expires=rfid_time()+300)
    db.session.add(challenge); db.session.add(OTPRequest(id=challenge.id,attempts=-1)); db.session.commit()
    session['rfid_pending'] = challenge.id
    session['auth_choice'] = ""
    return redirect(url_for('rfid_wait'))

@app.route('/login/rfid', methods=['GET','POST'])
def rfid_wait():
    abort(410)
    cid = session.get('rfid_pending')
    c = db.session.get(RFIDChallenge,cid) if cid else None
    if not c or c.used or c.expires <= rfid_time():
        session.clear(); flash('Security request expired. Sign in again.','error'); return redirect(url_for('login'))
    choice = session.get('auth_choice','')
    if request.method == 'POST' and not choice:
        choice = request.form.get('method','')
        if choice not in ('rfid','otp') or (choice == 'otp' and not otp_phone()): abort(400)
        if rfid_policy() and rfid_policy().locked: abort(403)
        c.approved = False
        row = OTPRequest.query.filter_by(id=c.id).with_for_update().first()
        if not row or row.attempts != -1: abort(409)
        row.attempts = 0 if choice == 'otp' else -2
        c.expires = rfid_time() + (300 if choice == 'otp' else 60)
        db.session.commit()
        session['auth_choice'] = choice
        return redirect(url_for('rfid_wait'))
    if request.method == 'POST' and choice == 'otp':
        if rfid_policy() and rfid_policy().locked: abort(403)
        row = OTPRequest.query.filter_by(id=cid).with_for_update().first()
        if not row or row.attempts >= 3: abort(403)
        row.attempts += 1
        if not hmac.compare_digest(request.form.get('otp',''), otp_code(cid)):
            if row.attempts >= 3: c.used = True
            db.session.commit(); flash('Incorrect OTP','error'); return redirect(url_for('rfid_wait'))
        c.approved = True
        db.session.flush()
    if request.method == 'POST' and choice in ('rfid','otp') and c.approved:
        if rfid_policy() and rfid_policy().locked: abort(403)
        user = db.session.get(User,c.user_id)
        if not user or not user.active or user.role != 'admin': abort(403)
        changed = RFIDChallenge.query.filter_by(id=cid,used=False,approved=True).filter(RFIDChallenge.expires > rfid_time()).update({'used':True})
        if changed != 1: db.session.rollback(); abort(409)
        log('RFID_LOGIN' if choice == 'rfid' else 'RFID_OTP_LOGIN',actor=user.username); db.session.commit()
        session.clear(); session.update(user_id=user.id,username=user.username,role=user.role,rfid_verified=True,rfid_epoch=rfid_policy().epoch if rfid_policy() else 'initial',rfid_activity=rfid_time())
        return redirect(url_for('dashboard'))
    return render_template('rfid_wait.html',approved=c.approved,remaining=max(0,c.expires-rfid_time()),choice=choice,otp_available=bool(otp_phone()))

class RFIDPresence(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    seen = db.Column(db.BigInteger, nullable=False)

def rfid_online():
    p = db.session.get(RFIDPresence, 1)
    return bool(p and rfid_time()-p.seen < 45)

@app.get('/api/rfid/status')
def rfid_status():
    secret = os.getenv('RFID_DEVICE_SECRET','')
    if len(secret)<32 or not hmac.compare_digest(request.headers.get('Authorization',''), 'Bearer '+secret): abort(401)
    p = db.session.get(RFIDPresence,1)
    if not p: p = RFIDPresence(id=1,seen=rfid_time()); db.session.add(p)
    else: p.seen=rfid_time()
    db.session.commit()
    rows = RFIDChallenge.query.filter_by(used=False,approved=False).filter(RFIDChallenge.expires > rfid_time()).filter(~RFIDChallenge.id.in_(db.session.query(OTPRequest.id).filter(OTPRequest.attempts != -2))).limit(2).all()
    return jsonify(remaining=max(0,rows[0].expires-rfid_time()) if len(rows)==1 else 0, challenge=rows[0].id if len(rows)==1 else '', locked=bool(rfid_policy() and rfid_policy().locked)),200,{'Cache-Control':'no-store'}

@app.get('/api/owl/admin-otp')
def owl_admin_otp_device():
    secret = os.getenv('RFID_DEVICE_SECRET','')
    if len(secret)<32 or not hmac.compare_digest(request.headers.get('Authorization',''), 'Bearer '+secret): abort(401)
    t = rfid_time()
    row = LoginOTP.query.filter_by(kind='admin',used=False).filter(LoginOTP.expires>t,LoginOTP.attempts<3).order_by(LoginOTP.created.desc()).first()
    return jsonify(otp=otp_code(row.id) if row else '', remaining=row.expires-t if row else 0),200,{'Cache-Control':'no-store'}

@app.get('/api/owl/otp')
def owl_otp_device():
    secret = os.getenv('RFID_DEVICE_SECRET','')
    if len(secret)<32 or not hmac.compare_digest(request.headers.get('Authorization',''), 'Bearer '+secret): abort(401)
    t = rfid_time()
    row = LoginOTP.query.filter(LoginOTP.used==False, LoginOTP.expires>t, LoginOTP.attempts<3, LoginOTP.delivered==False).order_by(LoginOTP.created).with_for_update(skip_locked=True).first()
    if not row: return jsonify(challenge=''),200,{'Cache-Control':'no-store'}
    row.delivered=True
    db.session.commit()
    return jsonify(challenge=row.id,otp=otp_code(row.id),mobile=row.mobile,kind=row.kind,remaining=row.expires-t),200,{'Cache-Control':'no-store'}

@app.get('/login/rfid/status')
def rfid_browser_status():
    c = db.session.get(RFIDChallenge,session.get('rfid_pending')) if session.get('rfid_pending') else None
    remaining = max(0,c.expires-rfid_time()) if c and not c.used else 0
    return jsonify(remaining=remaining,approved=bool(remaining and c.approved),online=rfid_online()),200,{'Cache-Control':'no-store'}

@app.post('/api/rfid/device')
def rfid_device():
    abort(410)
    secret = os.getenv('RFID_DEVICE_SECRET','')
    if len(secret)<32 or not hmac.compare_digest(request.headers.get('Authorization',''), 'Bearer '+secret): abort(401)
    data = request.get_json(silent=True) or {}
    uid = rfid_uid(data.get('uid',''))
    card = RFIDCard.query.filter_by(digest=rfid_digest(uid)).first()
    if not card:
        log('RFID_DENIED',actor='rfid-device'); db.session.commit(); return jsonify(ok=False,reason='unknown_card'),403
    if rfid_policy() and rfid_policy().locked: return jsonify(ok=False,reason='locked'),423
    # Refuse ambiguous concurrent browser requests rather than approve the wrong one.
    rows = RFIDChallenge.query.filter_by(user_id=card.user_id,used=False,approved=False).filter(RFIDChallenge.expires > rfid_time()).filter(~RFIDChallenge.id.in_(db.session.query(OTPRequest.id).filter(OTPRequest.attempts != -2))).limit(2).all()
    if len(rows)!=1: return jsonify(ok=False,reason='no_unique_request'),409
    c=rows[0]
    if not hmac.compare_digest(str(data.get('challenge','')),c.id): return jsonify(ok=False,reason='challenge_mismatch'),409
    changed=RFIDChallenge.query.filter_by(id=c.id,approved=False,used=False).filter(RFIDChallenge.expires > rfid_time()).update({'approved':True})
    if changed!=1: db.session.rollback(); abort(409)
    log('RFID_CARD_APPROVED',actor='rfid-device'); db.session.commit()
    return jsonify(ok=True)

@app.route('/admin/rfid',methods=['GET','POST'])
@auth('admin')
def rfid_settings():
    abort(410)
    if request.method=='POST':
        user=db.session.get(User,session['user_id'])
        if not check_password_hash(user.password_hash,request.form.get('password','')): abort(403)
        if request.form.get('policy') in ('revoke','lock','unlock'):
            policy=rfid_policy()
            if not policy: policy=RFIDPolicy(id=1,locked=False,epoch='initial'); db.session.add(policy)
            action=request.form['policy']
            if action=='lock': policy.locked=True
            elif action=='unlock': policy.locked=False
            policy.epoch=secrets.token_hex(32)
            RFIDChallenge.query.filter_by(used=False).delete()
            log('RFID_POLICY_'+action.upper())
        elif request.form.get('remove'):
            card=db.get_or_404(RFIDCard,int(request.form['remove']))
            if card.user_id!=user.id: abort(403)
            db.session.delete(card)
        else:
            digest=rfid_digest(rfid_uid(request.form.get('uid','')))
            if RFIDCard.query.filter_by(digest=digest).first(): abort(409)
            db.session.add(RFIDCard(user_id=user.id,digest=digest,label=request.form.get('label','Card')[:80]))
        RFIDChallenge.query.filter_by(user_id=user.id,used=False).delete()
        db.session.commit(); return redirect(url_for('rfid_settings'))
    return render_template('rfid_settings.html',cards=RFIDCard.query.filter_by(user_id=session['user_id']).all(),enabled=rfid_enabled(),online=rfid_online(),policy=rfid_policy(),events=Audit.query.filter(Audit.action.like('RFID_%')).order_by(Audit.id.desc()).limit(30).all())


class CustomerWallet(db.Model):
    mobile = db.Column(db.String(20), primary_key=True)
    balance = db.Column(db.Numeric(12,2), nullable=False, default=0)
    password_hash = db.Column(db.String(255))

class LoginOTP(db.Model):
    id = db.Column(db.String(64), primary_key=True)
    mobile = db.Column(db.String(20), nullable=False, index=True)
    kind = db.Column(db.String(20), nullable=False)
    user_id = db.Column(db.Integer)
    created = db.Column(db.BigInteger, nullable=False)
    expires = db.Column(db.BigInteger, nullable=False)
    attempts = db.Column(db.Integer, default=0, nullable=False)
    used = db.Column(db.Boolean, default=False, nullable=False)
    delivered = db.Column(db.Boolean, default=False, nullable=False)
    ip = db.Column(db.String(80), nullable=False)

def normalize_mobile(value):
    value = re.sub(r'[\s-]', '', str(value or ''))
    if re.fullmatch(r'[6-9][0-9]{9}',value): value = '+91'+value
    return value if re.fullmatch(r'\+91[6-9][0-9]{9}',value) else None

def otp_enabled(role): return os.getenv(role.upper()+'_OTP_ENABLED','1') != '0'
def user_mobile(user): return normalize_mobile(user.mobile or (os.getenv('OWL_OTP_MOBILE','') if user.role=='admin' else ''))

def ensure_wallet(phone):
    mobile = normalize_mobile(phone)
    if not mobile: raise ValueError('Invalid mobile')
    from sqlalchemy.dialects.postgresql import insert as pg_insert
    from sqlalchemy.dialects.sqlite import insert as sqlite_insert
    insert = pg_insert if db.engine.dialect.name=='postgresql' else sqlite_insert
    db.session.execute(insert(CustomerWallet).values(mobile=mobile,balance=0).on_conflict_do_nothing(index_elements=['mobile']))

def begin_otp(kind,mobile,uid=None):
    if not mobile: abort(403,'Registered mobile required; contact administrator')
    t=rfid_time(); ip=request.remote_addr or 'unknown'
    if LoginOTP.query.filter_by(mobile=mobile).filter(LoginOTP.created>t-60).count() or LoginOTP.query.filter_by(mobile=mobile).filter(LoginOTP.created>t-3600).count()>=5 or LoginOTP.query.filter_by(ip=ip).filter(LoginOTP.created>t-3600).count()>=30:
        abort(429,'OTP request limit reached; retry later')
    row=LoginOTP(id=secrets.token_hex(32),mobile=mobile,kind=kind,user_id=uid,created=t,expires=t+300,ip=ip)
    db.session.add(row); db.session.commit(); session.clear(); session['login_otp']=row.id
    return redirect(url_for('verify_login_otp'))

@app.route('/login/otp',methods=['GET','POST'])
def verify_login_otp():
    row=LoginOTP.query.filter_by(id=session.get('login_otp','')).with_for_update().first()
    if not row or row.used or row.expires<=rfid_time() or row.attempts>=3: abort(403,'OTP expired; restart login')
    if request.method=='POST':
        row.attempts+=1
        if not hmac.compare_digest(request.form.get('otp',''),otp_code(row.id)):
            db.session.commit(); flash('Incorrect OTP','error'); return redirect(url_for('verify_login_otp'))
        kind=row.kind; mobile=row.mobile; uid=row.user_id
        user=db.session.get(User,uid) if uid else None
        if kind!='customer' and (not user or not user.active or user_mobile(user)!=mobile or (kind!='terminal' and user.role!=kind)): abort(403)
        access=TerminalAccess.query.filter_by(user_id=uid,active=True).first() if kind=='terminal' else None
        if kind=='terminal' and not access: abort(403)
        if kind=='customer': ensure_wallet(mobile)
        row.used=True; db.session.commit(); session.clear(); session['otp_verified']=True
        if kind=='customer': session['customer_phone']=mobile; return redirect(url_for('customer_login'))
        if kind=='terminal':
            session.update(terminal_user_id=uid,terminal_code_version=hashlib.sha256(access.code_hash.encode()).hexdigest()); return redirect(url_for('terminal_dashboard'))
        session.update(user_id=uid,username=user.username,role=user.role); return redirect(url_for('dashboard'))
    return render_template('login_otp.html', mobile='******'+row.mobile[-4:])

@app.post('/staff/<int:uid>/mobile')
@auth('admin')
def staff_mobile(uid):
    user=db.get_or_404(User,uid); mobile=normalize_mobile(request.form.get('mobile'))
    if not mobile or user.role!='staff': abort(400)
    user.mobile=mobile; db.session.commit(); return redirect(url_for('staff'))

@app.post('/customer/password')
def customer_password():
    if not session.get('customer_phone') or not session.get('otp_verified'): abort(403)
    password=request.form.get('password','')
    if len(password)<12: abort(400,'Minimum 12 characters')
    wallet=db.session.get(CustomerWallet,session['customer_phone']); wallet.password_hash=generate_password_hash(password); db.session.commit()
    flash('Password saved','success'); return redirect(url_for('customer_login'))

@app.before_request
def otp_session_guard():
    uid=session.get('user_id') or session.get('terminal_user_id')
    if uid:
        user=db.session.get(User,uid)
        if user and otp_enabled(user.role) and not session.get('otp_verified'):
            terminal=bool(session.get('terminal_user_id')); session.clear(); return redirect(url_for('terminal_login' if terminal else 'login'))

@app.after_request
def private_otp_pages(response):
    if request.endpoint in ('customer_bills','customer_login','verify_login_otp','owl_otp_device','checkout','customer_emi','invoice','invoice_pdf','sms_bill_link','shared_bill_pdf'): response.headers['Cache-Control']='no-store'
    return response



class BillingTemplate(db.Model):
    kind=db.Column(db.String(12),primary_key=True)
    body=db.Column(db.String(500),nullable=False)
    enabled=db.Column(db.Boolean,default=True,nullable=False)

class BillingSMS(db.Model):
    id=db.Column(db.Integer,primary_key=True)
    order_id=db.Column(db.Integer,db.ForeignKey('order.id'),nullable=False)
    kind=db.Column(db.String(12),nullable=False)
    mobile=db.Column(db.String(20),nullable=False)
    body=db.Column(db.String(500),nullable=False)
    state=db.Column(db.String(20),default='queued',nullable=False)
    attempts=db.Column(db.Integer,default=0,nullable=False)
    lease=db.Column(db.String(64),default='')
    updated=db.Column(db.Integer,default=lambda:int(now().timestamp()),nullable=False)
    __table_args__=(db.UniqueConstraint('order_id','kind'),)

def enqueue_billing_sms(order,kind,resend=False):
    if os.getenv('BILLING_SMS_ENABLED','1')!='1': return
    mobile=normalize_mobile(order.phone)
    if not mobile: return False
    existing=BillingSMS.query.filter_by(order_id=order.id,kind=kind).with_for_update().first()
    if existing and not resend: return False
    if existing and (existing.state in ('queued','sending') or int(now().timestamp())-existing.updated<30): return False
    base=os.getenv('OWL_PUBLIC_URL','https://owldigital.shop').rstrip('/')
    if kind=='paid':
        for old in BillingSMS.query.filter_by(order_id=order.id,kind='pending',state='queued').all(): old.state='cancelled'
    from sms_format import DEFAULTS, clean_name, pdus
    template=db.session.get(BillingTemplate,kind)
    if template and not template.enabled: return
    link=base+'/b/'+bill_share_token(order)
    body=(template.body if template else DEFAULTS[kind]).format(name=clean_name(order.customer),order=order.order_no,amount=f'{order.total:.2f}',link=link)
    try: pdus(mobile,body)
    except ValueError:
        body=f'OWL STORE: {order.order_no} Rs. {order.total:.2f} {kind.upper()} {link}'

    if existing:
        existing.mobile=mobile; existing.body=body; existing.state='queued'; existing.attempts=0; existing.lease=''; existing.updated=int(now().timestamp())
    else: db.session.add(BillingSMS(order_id=order.id,kind=kind,mobile=mobile,body=body))
    return True

@app.post('/admin/orders/<int:order_id>/resend-sms')
@auth('admin')
def resend_bill_sms(order_id):
    order=Order.query.filter_by(id=order_id,deleted_at=None).with_for_update().first_or_404()
    if order.status not in ('PAID','PENDING','PAYMENT_REPORTED','PAYMENT_REJECTED'): abort(409)
    kind='paid' if order.status=='PAID' else 'pending'
    if enqueue_billing_sms(order,kind,resend=True):
        log('SMS_RESEND_REQUESTED',order,kind); db.session.commit(); flash('SMS queued for automatic submission','success')
    else:
        db.session.rollback(); flash('SMS already queued, recently attempted, disabled, or mobile invalid.','error')
    return redirect(url_for('orders'))


def billing_device_auth():
    secret=os.getenv('RFID_DEVICE_SECRET','')
    if len(secret)<32 or not hmac.compare_digest(request.headers.get('Authorization',''),'Bearer '+secret): abort(401)

@app.post('/api/owl/billing-sms/claim')
def billing_sms_claim():
    billing_device_auth(); t=int(now().timestamp())
    if request.headers.get('X-OWL-Multipart')!='1': return jsonify(id=0)
    # Expired leases have uncertain outcomes; never automatically resend.
    BillingSMS.query.filter(BillingSMS.state=='sending',BillingSMS.updated<t-600).update({'state':'uncertain'})
    row=BillingSMS.query.filter_by(state='queued').order_by(BillingSMS.id).with_for_update(skip_locked=True).first()
    if not row: db.session.commit(); return jsonify(id=0)
    order=db.session.get(Order,row.order_id)
    if not order or order.deleted_at or (row.kind=='pending' and order.status=='PAID'):
        row.state='cancelled'; db.session.commit(); return jsonify(id=0)
    row.state='sending'; row.lease=secrets.token_hex(16); row.attempts+=1; row.updated=t
    from sms_format import pdus
    base=os.getenv('OWL_PUBLIC_URL','https://owldigital.shop').rstrip('/')
    for prefix in ('/b/','/p/'):
        old=base+prefix+order.public_token
        if old in row.body and old+'.' not in row.body: row.body=row.body.replace(old,base+'/b/'+bill_share_token(order))
    try: parts=pdus(row.mobile,row.body)
    except (ValueError,AssertionError):
        row.state='failed'; db.session.commit(); return jsonify(id=0)
    result=dict(id=row.id,lease=row.lease,mobile=row.mobile,body=row.body,parts=parts); db.session.commit(); return jsonify(result)

@app.post('/api/owl/billing-sms/ack')
def billing_sms_ack():
    billing_device_auth(); data=request.get_json(silent=True) or {}
    row=db.session.get(BillingSMS,data.get('id'))
    if not row or not hmac.compare_digest(row.lease or '',str(data.get('lease',''))): abort(404)
    state=data.get('state')
    if state not in ('submitted','failed','uncertain'): abort(400)
    if row.state in ('sending','uncertain'):
        row.state='queued' if state=='failed' and row.attempts<3 else state; row.updated=int(now().timestamp()); db.session.commit()
    return jsonify(ok=True)

@app.get('/b/<token>')
def sms_bill_link(token):
    if '.' not in token: return redirect(url_for('invoice',token=token))
    order=shared_order(token)
    session['shared_bill']=order.public_token
    return render_digital_bill(order)

@app.get('/b/<token>/pdf')
def shared_bill_pdf(token):
    order=shared_order(token)
    return send_file(receipt_output(order),mimetype='application/pdf',as_attachment=True,download_name=f'{order.order_no}.pdf')

@app.get('/p/<token>')
def sms_pay_link(token): return redirect(url_for('checkout',token=token))

@app.get('/admin/sms')
@auth('admin')
def sms_centre():
    from sms_format import DEFAULTS
    templates={k:db.session.get(BillingTemplate,k) for k in DEFAULTS}
    return render_template('sms_centre.html',defaults=DEFAULTS,templates=templates,rows=BillingSMS.query.order_by(BillingSMS.id.desc()).limit(200).all())

@app.post('/admin/sms/templates/<kind>')
@auth('admin')
def sms_template_save(kind):
    from sms_format import DEFAULTS, pdus
    import string
    if kind not in DEFAULTS: abort(404)
    body=request.form.get('body','').replace('\r\n','\n').strip()
    try:
        fields={f for _,f,_,_ in string.Formatter().parse(body) if f is not None}
        if fields != {'name','order','amount','link'} or len(body)>500: raise ValueError()
        if any(spec or conv for _,f,spec,conv in string.Formatter().parse(body) if f is not None): raise ValueError()
        pdus('+919876543210',body.format(name='Customer'*5,order='OWL-261224-12345678-EMI01',amount='123456789.00',link=os.getenv('OWL_PUBLIC_URL','https://owldigital.shop').rstrip('/')+'/b/'+'x'*76))
    except (ValueError,KeyError,IndexError):
        flash('Invalid template. Use basic GSM characters and all four placeholders, within four segments.','error'); return redirect(url_for('sms_centre'))
    row=db.session.get(BillingTemplate,kind) or BillingTemplate(kind=kind)
    row.body=body; row.enabled=request.form.get('enabled')=='1'; db.session.add(row); db.session.commit()
    return redirect(url_for('sms_centre'))

@app.post('/admin/sms/<int:ident>/retry')
@auth('admin')
def sms_retry(ident):
    row=db.get_or_404(BillingSMS,ident)
    if row.state!='failed': abort(409)
    row.state='queued'; row.attempts=0; row.lease=''; db.session.commit(); return redirect(url_for('sms_centre'))


if __name__ == '__main__':
    app.run(port=int(os.environ.get('PORT', 5000)))
