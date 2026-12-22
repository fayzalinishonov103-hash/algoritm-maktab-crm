"""Tanishtiruv sahifasi va sinovga ariza (bitta markazli rejim)."""
from conftest import csrf, login


def test_public_page_and_request(A, client):
    r = client.get("/tanishuv")
    page = r.get_data(as_text=True)
    assert r.status_code == 200
    assert "har bir so'mi" in page and "Narxlar" in page and "Kelishuv" in page
    assert "−355 000" in page  # hisob daftari namunasi
    # Telefonsiz qabul qilinmaydi
    client.post("/tanishuv", data={"full_name": "A", "center_name": "B", "phone": "12", "csrf_token": csrf(client)})
    assert not A.query("SELECT id FROM product_requests WHERE center_name = 'B'")
    client.post("/tanishuv", data={"full_name": "Ali", "center_name": "<b>Nur</b> markazi", "phone": "+998 90 111 22 33",
                                   "city": "Samarqand", "csrf_token": csrf(client)})
    assert A.query("SELECT id FROM product_requests WHERE city = 'Samarqand'")
    # Yashirin maydonni to'ldirgan bot yozilmaydi
    client.post("/tanishuv", data={"full_name": "Bot", "center_name": "Spam", "phone": "+998901112233",
                                   "website": "http://x", "csrf_token": csrf(client)})
    assert not A.query("SELECT id FROM product_requests WHERE center_name = 'Spam'")
    login(client, "admin", "admin123")
    page = client.get("/product-requests").get_data(as_text=True)
    assert "&lt;b&gt;Nur&lt;/b&gt; markazi" in page and "Samarqand" in page


def test_product_name_is_eduforce(client):
    page = client.get("/tanishuv").get_data(as_text=True)
    assert "EduForce" in page and "Algoritm CRM" not in page


def test_brand_mark_on_product_page(client):
    page = client.get("/tanishuv").get_data(as_text=True)
    assert "brand/belgi.svg" in page and "brand/favicon.svg" in page
    assert client.get("/static/brand/belgi.svg").status_code == 200
