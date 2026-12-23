from playwright.sync_api import sync_playwright
import time

URL = "https://zemengebeya.et/storeDetail?storeId=ckLY000001Oboy8SO7G4"

with sync_playwright() as p:
    browser = p.chromium.launch(headless=True)
    page = browser.new_page()
    page.goto(URL, wait_until="domcontentloaded")
    page.wait_for_selector(".offer-item", timeout=60000)

    for step in range(1, 26):
        page.wait_for_timeout(1500)

        active = page.locator(".el-pager li.is-active").inner_text() if page.locator(".el-pager li.is-active").count() else "Not detected"
        products = page.locator(".offer-name").all_inner_texts()
        next_button = page.locator(".el-pagination .btn-next")
        disabled = next_button.get_attribute("disabled")
        first_product = products[0] if products else "None"
        last_product = products[-1] if products else "None"

        print(f"Step {step}: Active page={active} | Products={len(products)}")
        print(f"  First: {first_product}")
        print(f"  Last:  {last_product}")
        print(f"  Next disabled: {disabled}")

        if disabled is not None:
            break

        next_button.click()
        page.wait_for_timeout(2000)

    browser.close()
