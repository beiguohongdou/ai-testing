"""迷你商城页面对象：只用稳定定位器（data-testid / role），绝不写 time.sleep。

注：本离线示例因测试服务绑定动态端口，才将 3 个页面合并在同一文件并由 __init__ 接收 base_url；
真实业务项目请按一页一文件拆进 pages/<page>_page.py，并在 __init__(self, page: Page) 中使用相对路径。
"""
from __future__ import annotations

from playwright.sync_api import Page, expect


class LoginPage:
    def __init__(self, page: Page, base_url: str):
        self.page = page
        self.base_url = base_url.rstrip("/")

    def open(self):
        self.page.goto(f"{self.base_url}/login")

    def login(self, user: str, password: str):
        self.page.get_by_test_id("username").fill(user)
        self.page.get_by_test_id("password").fill(password)
        self.page.get_by_test_id("login-btn").click()


class ShopPage:
    def __init__(self, page: Page, base_url: str):
        self.page = page
        self.base_url = base_url.rstrip("/")
        self.toast = page.get_by_test_id("toast")

    def open(self):
        self.page.goto(f"{self.base_url}/shop")

    def add_item(self, product_id: str):
        self.page.get_by_test_id(f"add-{product_id}").click()
        expect(self.toast).to_contain_text("已加入购物车")

    def go_cart(self):
        self.page.get_by_test_id("go-cart").click()


class CartPage:
    def __init__(self, page: Page, base_url: str):
        self.page = page
        self.base_url = base_url.rstrip("/")
        self.empty_hint = page.get_by_test_id("empty-cart")
        self.total = page.get_by_test_id("cart-total")
        self.checkout_btn = page.get_by_test_id("checkout-btn")
        self.order_success = page.get_by_test_id("order-success")
        self.order_id = page.get_by_test_id("order-id")

    def open(self):
        self.page.goto(f"{self.base_url}/cart")

    def checkout(self):
        self.checkout_btn.click()
