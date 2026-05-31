import sqlite3
import os
from datetime import date
from flask import Flask, render_template, request, redirect, url_for, flash

app = Flask(__name__)
app.secret_key = 'timesheet-secret-key'

DATABASE = os.path.join(app.instance_path, 'timesheet.db')


def get_db():
    conn = sqlite3.connect(DATABASE)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    os.makedirs(app.instance_path, exist_ok=True)
    with app.app_context():
        db = get_db()
        db.executescript('''
            CREATE TABLE IF NOT EXISTS daily_entries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                date TEXT NOT NULL UNIQUE,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS time_entries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                entry_id INTEGER NOT NULL,
                start_minute INTEGER NOT NULL CHECK(start_minute >= 0 AND start_minute < 1440),
                content TEXT DEFAULT '',
                FOREIGN KEY (entry_id) REFERENCES daily_entries(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS expenses (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                entry_id INTEGER NOT NULL,
                amount REAL NOT NULL,
                category TEXT NOT NULL,
                description TEXT DEFAULT '',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (entry_id) REFERENCES daily_entries(id) ON DELETE CASCADE
            );
        ''')
        # ---- 数据迁移：hourly_slots → time_entries ----
        try:
            db.execute('SELECT COUNT(*) FROM hourly_slots')
            has_old = True
        except sqlite3.OperationalError:
            has_old = False

        if has_old:
            entries = db.execute('SELECT id, date FROM daily_entries').fetchall()
            for entry in entries:
                cnt = db.execute(
                    'SELECT COUNT(*) FROM time_entries WHERE entry_id = ?', (entry['id'],)
                ).fetchone()[0]
                if cnt > 0:
                    continue
                slots = db.execute(
                    'SELECT hour, minute_offset, content FROM hourly_slots WHERE entry_id = ? ORDER BY hour',
                    (entry['id'],)
                ).fetchall()
                migrated = False
                for s in slots:
                    if s['content'].strip():
                        start = s['hour'] * 60 + (s['minute_offset'] or 0)
                        db.execute(
                            'INSERT INTO time_entries (entry_id, start_minute, content) VALUES (?, ?, ?)',
                            (entry['id'], start, s['content'])
                        )
                        migrated = True
                if not migrated:
                    db.execute(
                        'INSERT INTO time_entries (entry_id, start_minute, content) VALUES (?, ?, ?)',
                        (entry['id'], 0, '')
                    )
            db.commit()

        db.close()


init_db()


def _min_to_str(m):
    return f"{m // 60:02d}:{m % 60:02d}"


def get_or_create_entry(date_str):
    """获取某天的记录，不存在则创建（自动继承最近一天的时段分布）"""
    db = get_db()
    entry = db.execute(
        'SELECT * FROM daily_entries WHERE date = ?', (date_str,)
    ).fetchone()

    if entry is None:
        cursor = db.execute(
            'INSERT INTO daily_entries (date) VALUES (?)', (date_str,)
        )
        entry_id = cursor.lastrowid

        # 从最近一天的记录中复制时段分布
        latest = db.execute(
            'SELECT start_minute, content FROM time_entries '
            'WHERE entry_id = (SELECT id FROM daily_entries WHERE date < ? ORDER BY date DESC LIMIT 1) '
            'ORDER BY start_minute',
            (date_str,)
        ).fetchall()

        if latest:
            for t in latest:
                db.execute(
                    'INSERT INTO time_entries (entry_id, start_minute, content) VALUES (?, ?, ?)',
                    (entry_id, t['start_minute'], t['content'])
                )
        else:
            # 没有任何历史记录时，创建一个 00:00 占位
            db.execute(
                'INSERT INTO time_entries (entry_id, start_minute, content) VALUES (?, ?, ?)',
                (entry_id, 0, '')
            )

        db.commit()
        entry = db.execute(
            'SELECT * FROM daily_entries WHERE id = ?', (entry_id,)
        ).fetchone()

    db.close()
    return entry


def get_entries_with_end(entry_id):
    """获取某天所有时段，带上计算出的 end_minute"""
    db = get_db()
    rows = db.execute(
        'SELECT * FROM time_entries WHERE entry_id = ? ORDER BY start_minute',
        (entry_id,)
    ).fetchall()
    db.close()

    result = []
    for i, row in enumerate(rows):
        end_minute = rows[i + 1]['start_minute'] if i + 1 < len(rows) else 1440
        result.append({
            'id': row['id'],
            'start_minute': row['start_minute'],
            'end_minute': end_minute,
            'content': row['content']
        })
    return result


def get_expenses(entry_id):
    """获取某天的所有支出记录"""
    db = get_db()
    expenses = db.execute(
        'SELECT * FROM expenses WHERE entry_id = ? ORDER BY created_at DESC',
        (entry_id,)
    ).fetchall()
    db.close()
    return expenses


def get_expense_total(entry_id):
    """获取某天的支出总额"""
    db = get_db()
    row = db.execute(
        'SELECT SUM(amount) as total FROM expenses WHERE entry_id = ?',
        (entry_id,)
    ).fetchone()
    db.close()
    return row['total'] or 0.0


def get_expense_by_category(entry_id):
    """获取某天的各分类支出"""
    db = get_db()
    rows = db.execute(
        'SELECT category, SUM(amount) as total, COUNT(*) as count FROM expenses WHERE entry_id = ? GROUP BY category ORDER BY total DESC',
        (entry_id,)
    ).fetchall()
    db.close()
    return rows


@app.route('/')
def index():
    """首页：展示所有有记录的日期"""
    db = get_db()
    entries = db.execute(
        'SELECT * FROM daily_entries ORDER BY date DESC'
    ).fetchall()
    db.close()

    today_str = date.today().isoformat()
    has_today = any(e['date'] == today_str for e in entries)

    return render_template('index.html', entries=entries, today=today_str, has_today=has_today)


@app.route('/today')
def go_today():
    """跳转到今天的记录表"""
    return redirect(url_for('view_day', date_str=date.today().isoformat()))


@app.route('/day/<date_str>', methods=['GET', 'POST'])
def view_day(date_str):
    """查看/编辑某天的记录表"""
    try:
        date.fromisoformat(date_str)
    except ValueError:
        flash('日期格式无效', 'error')
        return redirect(url_for('index'))

    if request.method == 'POST':
        entry = get_or_create_entry(date_str)
        db = get_db()

        # 收集已有 ID
        existing_ids = set(
            r['id'] for r in db.execute(
                'SELECT id FROM time_entries WHERE entry_id = ?', (entry['id'],)
            ).fetchall()
        )
        submitted_ids = set()

        # 处理每行：key 为 start_{id} / content_{id}
        for key in request.form:
            if not key.startswith('start_'):
                continue
            id_str = key[len('start_'):]
            start_str = request.form[key].strip()
            content = request.form.get(f'content_{id_str}', '').strip()

            if not start_str:
                continue
            try:
                h, m = (int(x) for x in start_str.split(':'))
                start_minute = h * 60 + m
                if start_minute < 0 or start_minute >= 1440:
                    continue
            except (ValueError, IndexError):
                continue

            if id_str.isdigit():
                eid = int(id_str)
                db.execute(
                    'UPDATE time_entries SET start_minute = ?, content = ? WHERE id = ? AND entry_id = ?',
                    (start_minute, content, eid, entry['id'])
                )
                submitted_ids.add(eid)
            elif id_str.startswith('new_'):
                cur = db.execute(
                    'INSERT INTO time_entries (entry_id, start_minute, content) VALUES (?, ?, ?)',
                    (entry['id'], start_minute, content)
                )
                submitted_ids.add(cur.lastrowid)

        # 删除未提交的行
        for eid in existing_ids - submitted_ids:
            db.execute('DELETE FROM time_entries WHERE id = ? AND entry_id = ?', (eid, entry['id']))

        # 去重：同一起始时间只保留 ID 最小的
        all_rows = db.execute(
            'SELECT id, start_minute FROM time_entries WHERE entry_id = ? ORDER BY start_minute, id',
            (entry['id'],)
        ).fetchall()
        seen = set()
        dup_ids = []
        for r in all_rows:
            if r['start_minute'] in seen:
                dup_ids.append(r['id'])
            else:
                seen.add(r['start_minute'])
        for did in dup_ids:
            db.execute('DELETE FROM time_entries WHERE id = ?', (did,))

        # 确保至少有一行
        cnt = db.execute(
            'SELECT COUNT(*) FROM time_entries WHERE entry_id = ?', (entry['id'],)
        ).fetchone()[0]
        if cnt == 0:
            db.execute(
                'INSERT INTO time_entries (entry_id, start_minute, content) VALUES (?, ?, ?)',
                (entry['id'], 0, '')
            )

        db.commit()
        db.close()
        flash(f'{date_str} 的记录已保存 ✅', 'success')
        return redirect(url_for('view_day', date_str=date_str))

    entry = get_or_create_entry(date_str)
    slots = get_entries_with_end(entry['id'])
    expenses = get_expenses(entry['id'])
    expense_total = get_expense_total(entry['id'])
    expense_categories = get_expense_by_category(entry['id'])
    return render_template('daily.html', date_str=date_str, slots=slots,
                           today=date.today().isoformat(),
                           expenses=expenses,
                           expense_total=expense_total,
                           expense_categories=expense_categories)


@app.route('/day/<date_str>/expense/add', methods=['POST'])
def add_expense(date_str):
    """添加一笔支出"""
    try:
        date.fromisoformat(date_str)
    except ValueError:
        flash('日期格式无效', 'error')
        return redirect(url_for('index'))

    amount = request.form.get('amount', '').strip()
    category = request.form.get('category', '').strip()
    description = request.form.get('description', '').strip()

    if not amount:
        flash('请填写金额', 'error')
        return redirect(url_for('view_day', date_str=date_str))
    if not category:
        flash('请选择分类', 'error')
        return redirect(url_for('view_day', date_str=date_str))

    try:
        amount = float(amount)
        if amount <= 0:
            raise ValueError
    except ValueError:
        flash('金额格式不正确', 'error')
        return redirect(url_for('view_day', date_str=date_str))

    entry = get_or_create_entry(date_str)
    db = get_db()
    db.execute(
        'INSERT INTO expenses (entry_id, amount, category, description) VALUES (?, ?, ?, ?)',
        (entry['id'], amount, category, description)
    )
    db.commit()
    db.close()

    flash(f'已记录 {category} {amount:.2f} 元 💰', 'success')
    return redirect(url_for('view_day', date_str=date_str))


@app.route('/day/<date_str>/expense/<int:expense_id>/delete', methods=['POST'])
def delete_expense(date_str, expense_id):
    """删除一笔支出"""
    db = get_db()
    db.execute('DELETE FROM expenses WHERE id = ?', (expense_id,))
    db.commit()
    db.close()
    flash('支出记录已删除 🗑️', 'success')
    return redirect(url_for('view_day', date_str=date_str))


@app.route('/day/<date_str>/delete', methods=['POST'])
def delete_day(date_str):
    """删除某天的全部记录"""
    db = get_db()
    db.execute('DELETE FROM daily_entries WHERE date = ?', (date_str,))
    db.commit()
    db.close()
    flash(f'{date_str} 的记录已删除 🗑️', 'success')
    return redirect(url_for('index'))


if __name__ == '__main__':
    app.run(debug=True, host='0.0.0.0', port=5000)
