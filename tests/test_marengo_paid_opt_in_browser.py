"""Browser acceptance for the explicit Marengo paid-Legacy opt-in control."""
from __future__ import annotations

import importlib
import json
import threading
from http.server import ThreadingHTTPServer

from playwright.sync_api import sync_playwright

from video_director import config, model_config


def test_saved_marengo_key_stays_off_until_user_checks_and_saves_paid_opt_in(tmp_path, monkeypatch):
    storage = tmp_path / "storage"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    monkeypatch.setattr(config, "composer_storage_root", lambda: storage)
    storage.mkdir(parents=True)
    config_path = storage / "model_config.json"
    config_path.write_text(json.dumps({
        "llm": {
            "api_key": "fixture-local-llm-secret",
            "base_url": "https://llm.example/v1",
            "model": "fixture-model",
        },
        "hyperframes": {
            "api_key": "fixture-local-render-secret",
            "base_url": "https://render.example/v1",
            "model": "render-model",
        },
        "stock_pexels": {
            "api_key": "fixture-local-stock-secret",
            "base_url": "https://api.pexels.com",
            "model": "videos/search",
        },
        "semantic_rerank": {
            "api_key": "fixture-local-marengo-secret",
            "base_url": "https://api.twelvelabs.io",
            "model": "marengo3.5",
        },
    }), encoding="utf-8")
    before = config_path.read_bytes()
    model_config._cache = None

    import webui.server as web_server
    web_server = importlib.reload(web_server)
    monkeypatch.setattr(web_server, "COMPOSER_ROOT", storage)
    server = ThreadingHTTPServer(("127.0.0.1", 0), web_server.Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            page = browser.new_page(viewport={"width": 1440, "height": 1000})
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            try:
                response = page.goto(
                    f"http://127.0.0.1:{server.server_port}/",
                    wait_until="domcontentloaded",
                )
                assert response and response.status == 200
                page.evaluate("switchTab('settings')")
                page.wait_for_function(
                    "Array.isArray(window.MODEL_ROLES) && Array.isArray(window.RENDER_ROLES)"
                )
                # The settings redesign intentionally keeps API fields in a
                # collapsed native <details> section until the user expands it.
                # Exercise that path before interacting with the paid opt-in.
                page.locator("#pane-settings details.settings-section").first.locator(
                    "summary"
                ).click()
                page.locator("#mc-semantic_rerank-opt-in").wait_for(state="visible")

                assert page.locator("#mc-semantic_rerank-key").input_value() == "（已保存）"
                assert page.locator("#mc-semantic_rerank-opt-in").is_checked() is False
                settings_text = page.locator("#pane-settings").inner_text()
                assert "fixture-local-marengo-secret" not in settings_text
                assert config_path.read_bytes() == before

                page.locator("#mc-semantic_rerank-opt-in").check()
                page.locator("#mc-llm-model").fill("fixture-model-updated")
                page.locator("#pane-settings button").filter(
                    has_text="保存模型配置"
                ).click()
                page.wait_for_function(
                    "document.getElementById('llm-save-status')?.textContent === '已保存并立即生效'"
                )

                saved = json.loads(config_path.read_text(encoding="utf-8"))
                assert saved["llm"]["model"] == "fixture-model-updated"
                assert saved["llm"]["api_key"] == "fixture-local-llm-secret"
                assert saved["hyperframes"]["api_key"] == "fixture-local-render-secret"
                assert saved["stock_pexels"]["api_key"] == "fixture-local-stock-secret"
                assert saved["semantic_rerank"]["api_key"] == "fixture-local-marengo-secret"
                assert saved["semantic_rerank"]["opt_in_enabled"] is True
                assert not errors, errors
            finally:
                browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        model_config._cache = None
