import html
import os
from fastapi import FastAPI, Form, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from mock_ops_admin.db import get_conn, init_db

app = FastAPI(title="Internal Ops Admin")
init_db(reset=False)
_UI_VERSION_OVERRIDE: str | None = None


def get_ui_version() -> str:
    if _UI_VERSION_OVERRIDE is not None:
        return _UI_VERSION_OVERRIDE
    return os.getenv("UI_VERSION", "v1").lower()


def render_page(title: str, body: str, active_nav: str = "dashboard") -> HTMLResponse:
    ui_v = get_ui_version()
    global_search_html = (
        '<form action="/orders" method="get" style="margin-left:auto;">'
        '<input type="text" name="q" placeholder="Quick Search..." aria-label="Global Search" />'
        "</form>"
        if ui_v == "v2"
        else ""
    )
    page_html = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <title>{html.escape(title)} - OpsAdmin</title>
  <style>
    body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; margin: 0; background: #f6f8fa; color: #1f2328; }}
    header {{ background: #1f2937; color: #fff; padding: 12px 24px; display: flex; align-items: center; gap: 20px; }}
    header a {{ color: #d1d5db; text-decoration: none; font-weight: 500; }}
    header a.active {{ color: #fff; text-decoration: underline; }}
    main {{ max-width: 1100px; margin: 24px auto; padding: 0 16px; }}
    .card {{ background: #fff; border: 1px solid #d0d7de; border-radius: 8px; padding: 16px; margin-bottom: 16px; }}
    .grid {{ display: grid; grid-template-columns: repeat(3, 1fr); gap: 16px; }}
    table {{ width: 100%; border-collapse: collapse; margin-top: 12px; }}
    th, td {{ border-bottom: 1px solid #e5e7eb; padding: 10px 8px; text-align: left; font-size: 14px; }}
    th {{ background: #f9fafb; }}
    input, select, textarea {{ padding: 6px 10px; border: 1px solid #cbd5e1; border-radius: 4px; font-size: 14px; }}
    button {{ background: #2563eb; color: #fff; border: none; padding: 7px 14px; border-radius: 4px; cursor: pointer; font-size: 14px; }}
    button.danger {{ background: #dc2626; }}
    .badge {{ display: inline-block; padding: 2px 8px; border-radius: 12px; font-size: 12px; background: #e5e7eb; }}
    .row-form {{ display: flex; gap: 8px; align-items: center; flex-wrap: wrap; }}
    .field {{ margin-bottom: 12px; }}
    .field label {{ display: block; font-weight: 600; margin-bottom: 4px; }}
  </style>
</head>
<body>
  <header>
    <strong>OpsAdmin ({ui_v})</strong>
    <nav aria-label="Main Navigation" style="display:flex; gap:16px;">
      <a href="/" class="{'active' if active_nav == 'dashboard' else ''}">Dashboard</a>
      <a href="/orders" class="{'active' if active_nav == 'orders' else ''}">Orders</a>
      <a href="/products" class="{'active' if active_nav == 'products' else ''}">Products</a>
      <a href="/tickets" class="{'active' if active_nav == 'tickets' else ''}">Tickets</a>
    </nav>
    {global_search_html}
  </header>
  <main>
    <h1>{html.escape(title)}</h1>
    {body}
  </main>
</body>
</html>"""
    return HTMLResponse(content=page_html)


@app.get("/", response_class=HTMLResponse)
def dashboard():
    conn = get_conn()
    orders_total = conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0]
    paid_orders = conn.execute("SELECT COUNT(*) FROM orders WHERE status='paid'").fetchone()[0]
    open_tickets = conn.execute("SELECT COUNT(*) FROM tickets WHERE status='open'").fetchone()[0]
    low_stock = conn.execute("SELECT COUNT(*) FROM products WHERE stock < 15").fetchone()[0]
    conn.close()

    body = f"""
    <div class="grid">
      <div class="card"><h3>Total Orders</h3><p>{orders_total} ({paid_orders} ready to ship)</p><a href="/orders">Manage Orders</a></div>
      <div class="card"><h3>Open Tickets</h3><p>{open_tickets} awaiting action</p><a href="/tickets">Manage Tickets</a></div>
      <div class="card"><h3>Low Stock Products</h3><p>{low_stock} items &lt; 15 units</p><a href="/products">Manage Products</a></div>
    </div>
    """
    return render_page("Operations Dashboard", body, "dashboard")


@app.get("/orders", response_class=HTMLResponse)
def list_orders(q: str = Query(default=""), status: str = Query(default="all")):
    conn = get_conn()
    sql = "SELECT * FROM orders WHERE 1=1"
    params = []
    if q.strip():
        sql += " AND (order_id LIKE ? OR customer_name LIKE ? OR sku LIKE ?)"
        like = f"%{q.strip()}%"
        params.extend([like, like, like])
    if status != "all":
        sql += " AND status = ?"
        params.append(status)
    sql += " ORDER BY order_id"
    rows = conn.execute(sql, params).fetchall()
    conn.close()

    options = "".join(
        f'<option value="{s}" {"selected" if status == s else ""}>{s}</option>'
        for s in ["all", "pending", "paid", "shipped", "completed", "refunded"]
    )
    rows_html = "".join(
        f"""<tr>
          <td><a href="/orders/{html.escape(r['order_id'])}">{html.escape(r['order_id'])}</a></td>
          <td>{html.escape(r['customer_name'])}</td>
          <td>{html.escape(r['sku'])} (x{r['qty']})</td>
          <td>${r['total_amount']:.2f}</td>
          <td><span class="badge">{html.escape(r['status'])}</span></td>
          <td>{html.escape(r['tracking_no'] or '-')}</td>
          <td><a href="/orders/{html.escape(r['order_id'])}">Edit</a></td>
        </tr>"""
        for r in rows
    )

    body = f"""
    <div class="card">
      <form class="row-form" method="get" action="/orders">
        <label for="order_search">Search Orders</label>
        <input id="order_search" type="text" name="q" value="{html.escape(q)}" placeholder="Order ID, customer, or SKU" />
        <label for="order_status_filter">Status</label>
        <select id="order_status_filter" name="status">{options}</select>
        <button type="submit">Filter Orders</button>
      </form>
      <table>
        <thead><tr><th>Order ID</th><th>Customer</th><th>Item</th><th>Total</th><th>Status</th><th>Tracking</th><th>Action</th></tr></thead>
        <tbody>{rows_html or '<tr><td colspan="7">No orders found.</td></tr>'}</tbody>
      </table>
    </div>
    """
    return render_page("Orders", body, "orders")


@app.get("/orders/{order_id}", response_class=HTMLResponse)
def order_detail(order_id: str):
    conn = get_conn()
    order = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
    conn.close()
    if not order:
        return render_page("Order Not Found", "<div class='card'>Order not found.</div>", "orders")

    btn_label = "Save Order Changes" if get_ui_version() == "v2" else "Update Order"
    options = "".join(
        f'<option value="{s}" {"selected" if order["status"] == s else ""}>{s}</option>'
        for s in ["pending", "paid", "shipped", "completed", "refunded"]
    )
    body = f"""
    <div class="card">
      <p><strong>Order ID:</strong> {html.escape(order['order_id'])}</p>
      <p><strong>Customer:</strong> {html.escape(order['customer_name'])} ({html.escape(order['customer_email'])})</p>
      <p><strong>SKU / Qty:</strong> {html.escape(order['sku'])} x {order['qty']} (${order['total_amount']:.2f})</p>
      <form method="post" action="/orders/{html.escape(order['order_id'])}/update">
        <div class="field">
          <label for="status">Order Status</label>
          <select id="status" name="status">{options}</select>
        </div>
        <div class="field">
          <label for="tracking_no">Tracking Number</label>
          <input id="tracking_no" type="text" name="tracking_no" value="{html.escape(order['tracking_no'])}" />
        </div>
        <div class="field">
          <label for="note">Internal Note</label>
          <input id="note" type="text" name="note" value="{html.escape(order['note'])}" style="width: 360px;" />
        </div>
        <button type="submit">{btn_label}</button>
      </form>
    </div>
    """
    return render_page(f"Order {order_id}", body, "orders")


@app.post("/orders/{order_id}/update")
def update_order(
    order_id: str,
    status: str = Form(...),
    tracking_no: str = Form(default=""),
    note: str = Form(default=""),
):
    conn = get_conn()
    conn.execute(
        "UPDATE orders SET status = ?, tracking_no = ?, note = ? WHERE order_id = ?",
        (status.strip(), tracking_no.strip(), note.strip(), order_id),
    )
    conn.commit()
    conn.close()
    return RedirectResponse(url=f"/orders/{order_id}", status_code=303)


@app.get("/products", response_class=HTMLResponse)
def list_products(q: str = Query(default=""), category: str = Query(default="all")):
    conn = get_conn()
    sql = "SELECT * FROM products WHERE 1=1"
    params = []
    if q.strip():
        sql += " AND (sku LIKE ? OR name LIKE ?)"
        like = f"%{q.strip()}%"
        params.extend([like, like])
    if category != "all":
        sql += " AND category = ?"
        params.append(category)
    sql += " ORDER BY sku"
    rows = conn.execute(sql, params).fetchall()
    conn.close()

    cat_options = "".join(
        f'<option value="{c}" {"selected" if category == c else ""}>{c}</option>'
        for c in ["all", "electronics", "accessories", "home"]
    )
    rows_html = "".join(
        f"""<tr>
          <td><a href="/products/{html.escape(r['sku'])}">{html.escape(r['sku'])}</a></td>
          <td>{html.escape(r['name'])}</td>
          <td>{html.escape(r['category'])}</td>
          <td>${r['price']:.2f}</td>
          <td>{r['stock']}</td>
          <td>{r['discount_pct']}%</td>
          <td><a href="/products/{html.escape(r['sku'])}">Edit</a></td>
        </tr>"""
        for r in rows
    )
    create_btn = "Add Catalog Item" if get_ui_version() == "v2" else "Create Product"

    body = f"""
    <div class="card">
      <form class="row-form" method="get" action="/products">
        <label for="product_search">Search Products</label>
        <input id="product_search" type="text" name="q" value="{html.escape(q)}" placeholder="SKU or product name" />
        <label for="category_filter">Category</label>
        <select id="category_filter" name="category">{cat_options}</select>
        <button type="submit">Filter Products</button>
      </form>
      <table>
        <thead><tr><th>SKU</th><th>Name</th><th>Category</th><th>Price</th><th>Stock</th><th>Discount</th><th>Action</th></tr></thead>
        <tbody>{rows_html or '<tr><td colspan="7">No products found.</td></tr>'}</tbody>
      </table>
    </div>
    <div class="card">
      <h3>New Product</h3>
      <form class="row-form" method="post" action="/products/create">
        <input type="text" name="sku" aria-label="New SKU" placeholder="SKU-1011" required />
        <input type="text" name="name" aria-label="Product Name" placeholder="Product Name" required />
        <select name="category" aria-label="New Category">
          <option value="electronics">electronics</option>
          <option value="accessories">accessories</option>
          <option value="home">home</option>
        </select>
        <input type="number" step="0.01" name="price" aria-label="Price" placeholder="99.0" required />
        <input type="number" name="stock" aria-label="Stock" placeholder="50" required />
        <button type="submit">{create_btn}</button>
      </form>
    </div>
    """
    return render_page("Products", body, "products")


@app.post("/products/create")
def create_product(
    sku: str = Form(...),
    name: str = Form(...),
    category: str = Form(...),
    price: float = Form(...),
    stock: int = Form(...),
):
    conn = get_conn()
    conn.execute(
        "INSERT OR REPLACE INTO products (sku, name, category, price, stock, discount_pct) VALUES (?, ?, ?, ?, ?, 0)",
        (sku.strip(), name.strip(), category.strip(), price, stock),
    )
    conn.commit()
    conn.close()
    return RedirectResponse(url="/products", status_code=303)


@app.get("/products/{sku}", response_class=HTMLResponse)
def product_detail(sku: str):
    conn = get_conn()
    prod = conn.execute("SELECT * FROM products WHERE sku = ?", (sku,)).fetchone()
    conn.close()
    if not prod:
        return render_page("Product Not Found", "<div class='card'>Product not found.</div>", "products")

    prod_btn = "Save Product Changes" if get_ui_version() == "v2" else "Update Product"
    body = f"""
    <div class="card">
      <p><strong>SKU:</strong> {html.escape(prod['sku'])} | <strong>Name:</strong> {html.escape(prod['name'])} | <strong>Category:</strong> {html.escape(prod['category'])}</p>
      <form method="post" action="/products/{html.escape(prod['sku'])}/update">
        <div class="field">
          <label for="price">Price ($)</label>
          <input id="price" type="number" step="0.01" name="price" value="{prod['price']}" />
        </div>
        <div class="field">
          <label for="stock">Stock Quantity</label>
          <input id="stock" type="number" name="stock" value="{prod['stock']}" />
        </div>
        <div class="field">
          <label for="discount_pct">Discount (%)</label>
          <input id="discount_pct" type="number" min="0" max="90" name="discount_pct" value="{prod['discount_pct']}" />
        </div>
        <button type="submit">{prod_btn}</button>
      </form>
    </div>
    """
    return render_page(f"Product {sku}", body, "products")


@app.post("/products/{sku}/update")
def update_product(
    sku: str,
    price: float = Form(...),
    stock: int = Form(...),
    discount_pct: int = Form(...),
):
    conn = get_conn()
    conn.execute(
        "UPDATE products SET price = ?, stock = ?, discount_pct = ? WHERE sku = ?",
        (price, stock, discount_pct, sku),
    )
    conn.commit()
    conn.close()
    return RedirectResponse(url=f"/products/{sku}", status_code=303)


@app.get("/tickets", response_class=HTMLResponse)
def list_tickets(q: str = Query(default=""), status: str = Query(default="all")):
    conn = get_conn()
    sql = "SELECT * FROM tickets WHERE 1=1"
    params = []
    if q.strip():
        sql += " AND (ticket_id LIKE ? OR order_id LIKE ? OR customer_name LIKE ? OR issue LIKE ?)"
        like = f"%{q.strip()}%"
        params.extend([like, like, like, like])
    if status != "all":
        sql += " AND status = ?"
        params.append(status)
    sql += " ORDER BY ticket_id"
    rows = conn.execute(sql, params).fetchall()
    conn.close()

    options = "".join(
        f'<option value="{s}" {"selected" if status == s else ""}>{s}</option>'
        for s in ["all", "open", "in_progress", "resolved", "escalated"]
    )
    rows_html = "".join(
        f"""<tr>
          <td><a href="/tickets/{html.escape(r['ticket_id'])}">{html.escape(r['ticket_id'])}</a></td>
          <td>{html.escape(r['order_id'])}</td>
          <td>{html.escape(r['customer_name'])}</td>
          <td>{html.escape(r['issue'])}</td>
          <td>{html.escape(r['priority'])}</td>
          <td><span class="badge">{html.escape(r['status'])}</span></td>
          <td>{html.escape(r['assignee'])}</td>
          <td><a href="/tickets/{html.escape(r['ticket_id'])}">Handle</a></td>
        </tr>"""
        for r in rows
    )

    body = f"""
    <div class="card">
      <form class="row-form" method="get" action="/tickets">
        <label for="ticket_search">Search Tickets</label>
        <input id="ticket_search" type="text" name="q" value="{html.escape(q)}" placeholder="Ticket ID, Order ID, or keyword" />
        <label for="ticket_status_filter">Status</label>
        <select id="ticket_status_filter" name="status">{options}</select>
        <button type="submit">Filter Tickets</button>
      </form>
      <table>
        <thead><tr><th>Ticket</th><th>Order</th><th>Customer</th><th>Issue</th><th>Priority</th><th>Status</th><th>Assignee</th><th>Action</th></tr></thead>
        <tbody>{rows_html or '<tr><td colspan="8">No tickets found.</td></tr>'}</tbody>
      </table>
    </div>
    """
    return render_page("After-Sales Tickets", body, "tickets")


@app.get("/tickets/{ticket_id}", response_class=HTMLResponse)
def ticket_detail(ticket_id: str):
    conn = get_conn()
    tkt = conn.execute("SELECT * FROM tickets WHERE ticket_id = ?", (ticket_id,)).fetchone()
    conn.close()
    if not tkt:
        return render_page("Ticket Not Found", "<div class='card'>Ticket not found.</div>", "tickets")

    status_opts = "".join(
        f'<option value="{s}" {"selected" if tkt["status"] == s else ""}>{s}</option>'
        for s in ["open", "in_progress", "resolved", "escalated"]
    )
    assignee_opts = "".join(
        f'<option value="{a}" {"selected" if tkt["assignee"] == a else ""}>{a}</option>'
        for a in ["unassigned", "ops_lin", "ops_mei", "ops_kai"]
    )
    ticket_btn = "Submit Ticket Update" if get_ui_version() == "v2" else "Update Ticket"
    body = f"""
    <div class="card">
      <p><strong>Ticket ID:</strong> {html.escape(tkt['ticket_id'])} | <strong>Order:</strong> {html.escape(tkt['order_id'])}</p>
      <p><strong>Customer:</strong> {html.escape(tkt['customer_name'])} | <strong>Priority:</strong> {html.escape(tkt['priority'])}</p>
      <p><strong>Issue:</strong> {html.escape(tkt['issue'])}</p>
      <form method="post" action="/tickets/{html.escape(tkt['ticket_id'])}/update">
        <div class="field">
          <label for="assignee">Assignee</label>
          <select id="assignee" name="assignee">{assignee_opts}</select>
        </div>
        <div class="field">
          <label for="status">Ticket Status</label>
          <select id="status" name="status">{status_opts}</select>
        </div>
        <div class="field">
          <label for="resolution_note">Resolution Note</label>
          <input id="resolution_note" type="text" name="resolution_note" value="{html.escape(tkt['resolution_note'])}" style="width: 360px;" />
        </div>
        <div class="field">
          <label><input type="checkbox" name="refund_order" value="1" /> Also mark linked order ({html.escape(tkt['order_id'])}) as refunded</label>
        </div>
        <button type="submit">{ticket_btn}</button>
      </form>
    </div>
    """
    return render_page(f"Ticket {ticket_id}", body, "tickets")


@app.post("/tickets/{ticket_id}/update")
def update_ticket(
    ticket_id: str,
    assignee: str = Form(...),
    status: str = Form(...),
    resolution_note: str = Form(default=""),
    refund_order: str = Form(default=""),
):
    conn = get_conn()
    tkt = conn.execute("SELECT order_id FROM tickets WHERE ticket_id = ?", (ticket_id,)).fetchone()
    conn.execute(
        "UPDATE tickets SET assignee = ?, status = ?, resolution_note = ? WHERE ticket_id = ?",
        (assignee.strip(), status.strip(), resolution_note.strip(), ticket_id),
    )
    if refund_order == "1" and tkt:
        conn.execute("UPDATE orders SET status = 'refunded' WHERE order_id = ?", (tkt["order_id"],))
    conn.commit()
    conn.close()
    return RedirectResponse(url=f"/tickets/{ticket_id}", status_code=303)


# ==============================================================================
# Hidden evaluation & reset endpoints (NOT linked in UI, only for Hard Verifier)
# ==============================================================================
@app.post("/__admin/reset")
def admin_reset():
    init_db(reset=True)
    return JSONResponse({"status": "reset_ok"})


@app.post("/__admin/ui_version")
def admin_set_ui_version(version: str = Query(...)):
    global _UI_VERSION_OVERRIDE
    v = version.strip().lower()
    if v not in ("v1", "v2"):
        return JSONResponse({"error": "version must be 'v1' or 'v2'"}, status_code=400)
    _UI_VERSION_OVERRIDE = v
    return JSONResponse({"ui_version": get_ui_version()})


@app.get("/__admin/state")
def admin_state():
    conn = get_conn()
    data = {
        "ui_version": get_ui_version(),
        "products": [dict(r) for r in conn.execute("SELECT * FROM products ORDER BY sku").fetchall()],
        "orders": [dict(r) for r in conn.execute("SELECT * FROM orders ORDER BY order_id").fetchall()],
        "tickets": [dict(r) for r in conn.execute("SELECT * FROM tickets ORDER BY ticket_id").fetchall()],
    }
    conn.close()
    return JSONResponse(data)
