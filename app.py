import os, sqlite3, json
from datetime import datetime
from functools import wraps
import pandas as pd
from flask import Flask, render_template, request, redirect, url_for, session, flash, jsonify
from flask_socketio import SocketIO

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, 'fruit_app.db')
SUPPLIERS_XLSX = os.path.join(BASE_DIR, 'data', 'Таблица 1.xlsx')
ORDERS_XLSX = os.path.join(BASE_DIR, 'data', 'Таблица 2.xlsx')
MARKUP = 1.25

app = Flask(__name__)
app.config['SECRET_KEY'] = 'test-task-secret-key'
socketio = SocketIO(app, cors_allowed_origins='*', async_mode='threading')

USERS = {
    'buyer': {'password': 'buyer123', 'role': 'buyer', 'name': 'Закупщик'},
    'sales': {'password': 'sales123', 'role': 'sales', 'name': 'Менеджер продаж'},
    'director': {'password': 'director123', 'role': 'director', 'name': 'Руководитель'},
}

def db():
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    return con

def execute(sql, params=(), commit=True):
    con = db(); cur = con.cursor(); cur.execute(sql, params)
    if commit: con.commit()
    last_id = cur.lastrowid
    con.close(); return last_id

def query(sql, params=()):
    con = db(); rows = con.execute(sql, params).fetchall(); con.close(); return rows

def normalize_date(v):
    if pd.isna(v) or v == '': return ''
    if isinstance(v, datetime): return v.strftime('%Y-%m-%d')
    s = str(v).strip()
    for fmt in ('%d.%m.%Y', '%Y-%m-%d', '%d/%m/%Y'):
        try: return datetime.strptime(s, fmt).strftime('%Y-%m-%d')
        except ValueError: pass
    try: return pd.to_datetime(s, dayfirst=True).strftime('%Y-%m-%d')
    except Exception: return s

def parse_float(v, default=0.0):
    try:
        if v is None or v == '': return default
        return float(str(v).replace(',', '.'))
    except Exception:
        return default

def parse_int(v, default=0):
    try: return int(float(str(v).replace(',', '.')))
    except Exception: return default

def init_db():
    con = db(); cur = con.cursor()
    cur.executescript('''
    CREATE TABLE IF NOT EXISTS suppliers (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        fruit TEXT NOT NULL,
        purchase_price REAL NOT NULL,
        stock REAL NOT NULL,
        supplier_name TEXT NOT NULL,
        delivery_days INTEGER NOT NULL
    );
    CREATE TABLE IF NOT EXISTS orders (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        client TEXT NOT NULL,
        fruit TEXT NOT NULL,
        quantity REAL NOT NULL,
        order_date TEXT NOT NULL,
        client_delivery_date TEXT NOT NULL,
        supplier_name TEXT,
        sale_price REAL,
        amount REAL,
        purchase_cost REAL,
        profit REAL,
        status TEXT NOT NULL,
        reason TEXT,
        allocations TEXT,
        created_by TEXT
    );
    CREATE TABLE IF NOT EXISTS history (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_login TEXT,
        role TEXT,
        action TEXT,
        entity TEXT,
        entity_id INTEGER,
        details TEXT,
        created_at TEXT
    );
    ''')
    con.commit()
    suppliers_count = cur.execute('SELECT COUNT(*) FROM suppliers').fetchone()[0]
    orders_count = cur.execute('SELECT COUNT(*) FROM orders').fetchone()[0]
    con.close()
    if suppliers_count == 0 and os.path.exists(SUPPLIERS_XLSX):
        seed_suppliers()
    if orders_count == 0 and os.path.exists(ORDERS_XLSX):
        seed_orders()

def seed_suppliers():
    df = pd.read_excel(SUPPLIERS_XLSX)
    for _, r in df.iterrows():
        execute('INSERT INTO suppliers (fruit,purchase_price,stock,supplier_name,delivery_days) VALUES (?,?,?,?,?)', (
            str(r.get('Наименование','')).strip(),
            parse_float(r.get('Цена закупки (₸/кг)')),
            parse_float(r.get('Количество на складе (кг)')),
            str(r.get('Поставщик','')).strip(),
            parse_int(r.get('Срок поставки (дней)')),
        ))

def seed_orders():
    df = pd.read_excel(ORDERS_XLSX)
    for _, r in df.iterrows():
        create_order(
            client=str(r.get('Ресторан','')).strip(),
            fruit=str(r.get('Фрукт','')).strip(),
            quantity=parse_float(r.get('Количество (кг)')),
            order_date=normalize_date(r.get('Дата заказа')),
            delivery_date=normalize_date(r.get('Срок поставки')),
            created_by='sales',
            log=False
        )

def add_history(action, entity, entity_id, details=''):
    execute('INSERT INTO history (user_login, role, action, entity, entity_id, details, created_at) VALUES (?,?,?,?,?,?,?)', (
        session.get('username','system'), session.get('role','system'), action, entity, entity_id, details, datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    ))

def restore_allocations(allocations_text):
    if not allocations_text: return
    try: allocations = json.loads(allocations_text)
    except Exception: return
    for a in allocations:
        execute('UPDATE suppliers SET stock = stock + ? WHERE id=?', (a.get('quantity',0), a.get('supplier_id')), commit=True)

def choose_supplier_and_calculate(fruit, quantity, order_date, delivery_date):
    try:
        available_days = (datetime.strptime(delivery_date, '%Y-%m-%d') - datetime.strptime(order_date, '%Y-%m-%d')).days
    except Exception:
        return {'status': 'Требует ручного разбора', 'reason': 'Некорректные даты', 'supplier_name': None, 'sale_price': None, 'amount': None, 'purchase_cost': None, 'profit': None, 'allocations': []}
    if available_days <= 0:
        return {'status': 'Требует ручного разбора', 'reason': 'Дата поставки клиенту должна быть позже даты заказа', 'supplier_name': None, 'sale_price': None, 'amount': None, 'purchase_cost': None, 'profit': None, 'allocations': []}
    suppliers = query('SELECT * FROM suppliers WHERE fruit=? AND stock > 0 AND delivery_days < ? ORDER BY purchase_price ASC, delivery_days ASC', (fruit, available_days))
    if not suppliers:
        all_fruit = query('SELECT * FROM suppliers WHERE fruit=?', (fruit,))
        if not all_fruit:
            reason = 'Нет поставщиков по выбранному фрукту'
        else:
            reason = 'Нет поставщиков, которые успевают по срокам'
        return {'status': 'Требует ручного разбора', 'reason': reason, 'supplier_name': None, 'sale_price': None, 'amount': None, 'purchase_cost': None, 'profit': None, 'allocations': []}
    single = [s for s in suppliers if float(s['stock']) >= quantity]
    allocations = []
    if single:
        s = single[0]
        allocations = [{'supplier_id': s['id'], 'supplier_name': s['supplier_name'], 'quantity': quantity, 'purchase_price': s['purchase_price']}]
        status = 'Подобран поставщик'
    else:
        remaining = quantity
        for s in suppliers:
            take = min(float(s['stock']), remaining)
            if take > 0:
                allocations.append({'supplier_id': s['id'], 'supplier_name': s['supplier_name'], 'quantity': take, 'purchase_price': s['purchase_price']})
                remaining -= take
            if remaining <= 0.000001: break
        if remaining > 0.000001:
            return {'status': 'Требует ручного разбора', 'reason': 'Недостаточно товара у поставщиков с подходящими сроками', 'supplier_name': None, 'sale_price': None, 'amount': None, 'purchase_cost': None, 'profit': None, 'allocations': []}
        status = 'Подобран поставщик (разделён)'
    purchase_cost = sum(a['quantity'] * a['purchase_price'] for a in allocations)
    amount = sum(a['quantity'] * a['purchase_price'] * MARKUP for a in allocations)
    sale_price = amount / quantity if quantity else 0
    profit = amount - purchase_cost
    supplier_name = '; '.join([f"{a['supplier_name']} — {a['quantity']:g} кг" for a in allocations])
    return {'status': status, 'reason': '', 'supplier_name': supplier_name, 'sale_price': sale_price, 'amount': amount, 'purchase_cost': purchase_cost, 'profit': profit, 'allocations': allocations}

def create_order(client, fruit, quantity, order_date, delivery_date, created_by, log=True):
    calc = choose_supplier_and_calculate(fruit, quantity, order_date, delivery_date)
    for a in calc['allocations']:
        execute('UPDATE suppliers SET stock = stock - ? WHERE id=?', (a['quantity'], a['supplier_id']))
    oid = execute('''INSERT INTO orders (client,fruit,quantity,order_date,client_delivery_date,supplier_name,sale_price,amount,purchase_cost,profit,status,reason,allocations,created_by)
                     VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)''', (
        client, fruit, quantity, order_date, delivery_date, calc['supplier_name'], calc['sale_price'], calc['amount'], calc['purchase_cost'], calc['profit'], calc['status'], calc['reason'], json.dumps(calc['allocations'], ensure_ascii=False), created_by
    ))
    if log: add_history('Создание', 'Заказ', oid, f'{client}, {fruit}, {quantity:g} кг')
    socketio.emit('data_changed', {'entity': 'orders'})
    return oid

def recalc_order(order_id, client, fruit, quantity, order_date, delivery_date):
    old = query('SELECT * FROM orders WHERE id=?', (order_id,))
    if old: restore_allocations(old[0]['allocations'])
    calc = choose_supplier_and_calculate(fruit, quantity, order_date, delivery_date)
    for a in calc['allocations']:
        execute('UPDATE suppliers SET stock = stock - ? WHERE id=?', (a['quantity'], a['supplier_id']))
    execute('''UPDATE orders SET client=?, fruit=?, quantity=?, order_date=?, client_delivery_date=?, supplier_name=?, sale_price=?, amount=?, purchase_cost=?, profit=?, status=?, reason=?, allocations=? WHERE id=?''', (
        client, fruit, quantity, order_date, delivery_date, calc['supplier_name'], calc['sale_price'], calc['amount'], calc['purchase_cost'], calc['profit'], calc['status'], calc['reason'], json.dumps(calc['allocations'], ensure_ascii=False), order_id
    ))
    add_history('Редактирование', 'Заказ', order_id, f'{client}, {fruit}, {quantity:g} кг')
    socketio.emit('data_changed', {'entity': 'orders'})

def login_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if 'username' not in session: return redirect(url_for('login'))
        return fn(*args, **kwargs)
    return wrapper

def role_required(*roles):
    def dec(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            if session.get('role') not in roles:
                flash('Недостаточно прав для действия.', 'error')
                return redirect(request.referrer or url_for('dashboard'))
            return fn(*args, **kwargs)
        return wrapper
    return dec

def finance_data(user_scope=False):
    params = []
    where = "WHERE status LIKE 'Подобран%'"
    if user_scope:
        where += ' AND created_by=?'; params.append(session.get('username'))
    orders = query(f'SELECT * FROM orders {where}', params)
    revenue = sum(float(o['amount'] or 0) for o in orders)
    profit = sum(float(o['profit'] or 0) for o in orders)
    by_fruit = query(f"SELECT fruit, SUM(amount) revenue, SUM(profit) profit FROM orders {where} GROUP BY fruit ORDER BY profit DESC", params)
    by_client = query(f"SELECT client, SUM(amount) revenue, SUM(profit) profit FROM orders {where} GROUP BY client ORDER BY profit DESC", params)
    by_date = query(f"SELECT order_date, SUM(amount) revenue FROM orders {where} GROUP BY order_date ORDER BY order_date", params)
    return {'orders': orders, 'revenue': revenue, 'profit': profit, 'by_fruit': by_fruit, 'by_client': by_client, 'by_date': by_date}

@app.route('/', methods=['GET','POST'])
def login():
    if request.method == 'POST':
        username = request.form.get('username','').strip()
        password = request.form.get('password','')
        user = USERS.get(username)
        if user and user['password'] == password:
            session['username'] = username; session['role'] = user['role']; session['name'] = user['name']
            return redirect(url_for('dashboard'))
        flash('Неверный логин или пароль.', 'error')
    if 'username' in session: return redirect(url_for('dashboard'))
    return render_template('login.html')

@app.route('/logout')
def logout():
    session.clear(); return redirect(url_for('login'))

@app.route('/dashboard')
@login_required
def dashboard():
    scope = session.get('role') == 'sales'
    f = finance_data(user_scope=scope)
    total_orders = query('SELECT COUNT(*) c FROM orders')[0]['c']
    manual = query("SELECT COUNT(*) c FROM orders WHERE status='Требует ручного разбора'")[0]['c']
    suppliers = query('SELECT COUNT(*) c FROM suppliers')[0]['c']
    return render_template('dashboard.html', f=f, total_orders=total_orders, manual=manual, suppliers=suppliers)

@app.route('/suppliers')
@login_required
def suppliers():
    rows = query('SELECT * FROM suppliers ORDER BY fruit, purchase_price')
    return render_template('suppliers.html', rows=rows)

@app.route('/suppliers/create', methods=['POST'])
@login_required
@role_required('buyer','director')
def supplier_create():
    sid = execute('INSERT INTO suppliers (fruit,purchase_price,stock,supplier_name,delivery_days) VALUES (?,?,?,?,?)', (
        request.form['fruit'].strip(), parse_float(request.form['purchase_price']), parse_float(request.form['stock']), request.form['supplier_name'].strip(), parse_int(request.form['delivery_days'])
    ))
    add_history('Создание', 'Поставщик', sid, request.form['supplier_name'])
    socketio.emit('data_changed', {'entity':'suppliers'})
    return redirect(url_for('suppliers'))

@app.route('/suppliers/<int:sid>/edit', methods=['POST'])
@login_required
@role_required('buyer','director')
def supplier_edit(sid):
    execute('UPDATE suppliers SET fruit=?, purchase_price=?, stock=?, supplier_name=?, delivery_days=? WHERE id=?', (
        request.form['fruit'].strip(), parse_float(request.form['purchase_price']), parse_float(request.form['stock']), request.form['supplier_name'].strip(), parse_int(request.form['delivery_days']), sid
    ))
    add_history('Редактирование', 'Поставщик', sid, request.form['supplier_name'])
    socketio.emit('data_changed', {'entity':'suppliers'})
    return redirect(url_for('suppliers'))

@app.route('/suppliers/<int:sid>/delete', methods=['POST'])
@login_required
@role_required('buyer','director')
def supplier_delete(sid):
    execute('DELETE FROM suppliers WHERE id=?', (sid,))
    add_history('Удаление', 'Поставщик', sid, '')
    socketio.emit('data_changed', {'entity':'suppliers'})
    return redirect(url_for('suppliers'))

@app.route('/orders')
@login_required
def orders():
    rows = query('SELECT * FROM orders ORDER BY id DESC')
    fruits = query('SELECT DISTINCT fruit FROM suppliers ORDER BY fruit')
    return render_template('orders.html', rows=rows, fruits=[f['fruit'] for f in fruits])

@app.route('/orders/create', methods=['POST'])
@login_required
@role_required('sales','director')
def order_create():
    create_order(request.form['client'].strip(), request.form['fruit'].strip(), parse_float(request.form['quantity']), request.form['order_date'], request.form['client_delivery_date'], session.get('username'))
    return redirect(url_for('orders'))

@app.route('/orders/<int:oid>/edit', methods=['POST'])
@login_required
@role_required('sales','director')
def order_edit(oid):
    recalc_order(oid, request.form['client'].strip(), request.form['fruit'].strip(), parse_float(request.form['quantity']), request.form['order_date'], request.form['client_delivery_date'])
    return redirect(url_for('orders'))

@app.route('/orders/<int:oid>/delete', methods=['POST'])
@login_required
@role_required('sales','director')
def order_delete(oid):
    old = query('SELECT * FROM orders WHERE id=?', (oid,))
    if old: restore_allocations(old[0]['allocations'])
    execute('DELETE FROM orders WHERE id=?', (oid,))
    add_history('Удаление', 'Заказ', oid, '')
    socketio.emit('data_changed', {'entity':'orders'})
    return redirect(url_for('orders'))

@app.route('/finance')
@login_required
def finance():
    if session.get('role') == 'buyer':
        flash('Закупщик не имеет доступа к финансовой сводке.', 'error')
        return redirect(url_for('dashboard'))
    f = finance_data(user_scope=session.get('role') == 'sales')
    return render_template('finance.html', f=f)

@app.route('/history')
@login_required
@role_required('director')
def history():
    rows = query('SELECT * FROM history ORDER BY id DESC LIMIT 200')
    return render_template('history.html', rows=rows)

@app.route('/assistant', methods=['POST'])
@login_required
def assistant():
    if session.get('role') == 'buyer': return jsonify({'answer': 'У вашей роли нет доступа к финансовым данным.'})
    text = request.json.get('message','').lower()
    f = finance_data(user_scope=session.get('role') == 'sales')
    if 'клиент' in text and ('больше' in text or 'топ' in text or 'приб' in text):
        row = f['by_client'][0] if f['by_client'] else None
        ans = f"Больше всего прибыли принёс клиент: {row['client']} — {row['profit']:.0f} ₸." if row else 'Нет данных по прибыли.'
    elif 'фрукт' in text and ('больше' in text or 'топ' in text or 'приб' in text):
        row = f['by_fruit'][0] if f['by_fruit'] else None
        ans = f"Самый прибыльный фрукт: {row['fruit']} — {row['profit']:.0f} ₸." if row else 'Нет данных по фруктам.'
    elif 'выруч' in text:
        ans = f"Общая выручка: {f['revenue']:.0f} ₸."
    elif 'приб' in text:
        ans = f"Общая прибыль: {f['profit']:.0f} ₸."
    else:
        ans = 'Я могу ответить на вопросы о выручке, прибыли, самом прибыльном клиенте или фрукте.'
    return jsonify({'answer': ans})

@app.route('/api/ping')
@login_required
def api_ping():
    return jsonify({'ok': True, 'ts': datetime.now().isoformat()})

@app.template_filter('money')
def money(v):
    if v is None or v == '': return '—'
    try: return f"{float(v):,.0f} ₸".replace(',', ' ')
    except Exception: return v

@app.template_filter('num')
def num(v):
    if v is None or v == '': return '—'
    try: return f"{float(v):g}"
    except Exception: return v

if __name__ == '__main__':
    init_db()
    socketio.run(app, debug=True, host='127.0.0.1', port=5000, allow_unsafe_werkzeug=True)
