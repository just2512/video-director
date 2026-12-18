from __future__ import annotations

from pathlib import Path

from video_director.film_scene_runtime import (
    inject_scene_css,
    inject_scene_runtime,
)


def test_scene_bridge_is_injected_before_author_scripts():
    source = """<!doctype html><html><head><meta charset="utf-8"><script>window.authored = true;</script></head><body></body></html>"""
    result = inject_scene_runtime(source, "film-test", "scenes/title.html")
    assert result.index('data-vd-film-bridge="1"') < result.index("window.authored = true")
    assert "window.film.frame(t)" in result
    assert "film-frame:ready" in result


def test_scene_relative_media_paths_are_rewritten_inside_project_boundary():
    source = """<html><head><style>.card{background-image:url('../assets/card.png')}</style></head><body><img src="../assets/logo.png"><video poster="../assets/poster.jpg"></video><a href="#credits">credits</a><img src="data:image/png;base64,AAAA"><img src="https://example.com/remote.png"></body></html>"""
    result = inject_scene_runtime(source, "film-test", "scenes/title.html")
    assert "src=\"/api/editor/film/media?project_id=film-test&amp;src=assets%2Flogo.png\"" in result
    assert "poster=\"/api/editor/film/media?project_id=film-test&amp;src=assets%2Fposter.jpg\"" in result
    assert "url('/api/editor/film/media?project_id=film-test&src=assets%2Fcard.png')" in result
    assert 'href="#credits"' in result
    assert "data:image/png;base64,AAAA" in result
    assert "https://example.com/remote.png" in result


def test_css_rewriter_resolves_paths_relative_to_the_stylesheet():
    source = ".hero { background: url('../images/hero.webp'); mask: url(#shape); }"
    result = inject_scene_css(source, "film-test", "scenes/css/theme.css", "/media")
    assert "url('/media?project_id=film-test&src=scenes%2Fimages%2Fhero.webp')" in result
    assert "url(#shape)" in result


def test_inline_style_and_css_import_dependencies_are_rewritten():
    html_source = """<html><head></head><body>
      <div id="poster" style="background-image:url('../assets/poster.png')"></div>
    </body></html>"""
    rewritten_html = inject_scene_runtime(html_source, "film-test", "scenes/title.html", "/media")
    assert "style=\"background-image:url('/media?project_id=film-test&amp;src=assets%2Fposter.png')\"" in rewritten_html

    css_source = '@import "fonts/theme.css"; .title{background:url("../assets/title.png")}'
    rewritten_css = inject_scene_css(css_source, "film-test", "scenes/css/main.css", "/media")
    assert "@import url('/media?project_id=film-test&src=scenes%2Fcss%2Ffonts%2Ftheme.css')" in rewritten_css
    assert "url('/media?project_id=film-test&src=scenes%2Fassets%2Ftitle.png')" in rewritten_css


def test_bridge_contract_includes_exact_time_and_deterministic_primitives():
    source = inject_scene_runtime(
        "<html><head></head><body></body></html>",
        "film-test",
        "scenes/motion.html",
    )
    assert "NativeDate" in source
    assert "Math.random = function" in source
    assert "window.performance, 'now'" in source
    assert "animation.currentTime = t * 1000" in source
    assert "window.film.frame(t)" in source


def test_frame_protocol_executes_scene_at_the_requested_local_time():
    from playwright.sync_api import sync_playwright

    scene = inject_scene_runtime(
        """<!doctype html><html><head></head><body><script>
        window.film = {
          ready: Promise.resolve(),
          frame: function (t) {
            document.body.dataset.frameTime = String(t);
            parent.postMessage({type: 'scene-drew', time: t}, '*');
          }
        };
        </script></body></html>""",
        "film-test",
        "scenes/motion.html",
    )
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True, args=["--no-sandbox"])
        page = browser.new_page()
        page.set_content("""<!doctype html><html><body>
          <iframe id="scene" sandbox="allow-scripts"></iframe>
          <script>
            window.__sceneLoaded = false;
            window.__sceneReply = null;
            window.__sceneDrew = null;
            var sceneFrame = document.getElementById('scene');
            sceneFrame.addEventListener('load', function () { window.__sceneLoaded = true; });
            window.addEventListener('message', function (event) {
              if (event.source !== sceneFrame.contentWindow || !event.data) return;
              if (event.data.type === 'film-frame:ready') window.__sceneReply = event.data;
              if (event.data.type === 'scene-drew') window.__sceneDrew = event.data;
            });
          </script>
        </body></html>""")
        page.locator("#scene").evaluate("(frame, source) => { frame.srcdoc = source; }", scene)
        page.wait_for_function("window.__sceneLoaded === true", timeout=10000)
        page.evaluate("""() => document.getElementById('scene').contentWindow.postMessage(
          {type:'film-frame', time:1.25, frame:7}, '*')""")
        page.wait_for_function("window.__sceneReply !== null", timeout=10000)
        reply = page.evaluate("window.__sceneReply")
        drew = page.evaluate("window.__sceneDrew")
        assert reply["supported"] is True
        assert reply["error"] is None
        assert reply["frame"] == 7
        assert reply["time"] == 1.25
        assert drew == {"type": "scene-drew", "time": 1.25}
        browser.close()


def test_scene_inspector_selects_html_elements_and_applies_safe_overrides():
    from playwright.sync_api import sync_playwright

    scene = inject_scene_runtime(
        """<!doctype html><html><head><style>body{margin:0}</style></head>
        <body><h1 id="title" style="position:absolute;left:12px;top:15px">Original title</h1>
        <script>
        window.film={ready:Promise.resolve(),frame:function(t){
          document.body.dataset.frameTime=String(t);
          document.getElementById('title').textContent='Frame '+t;
        }};
        window.addEventListener('message',function(event){
          if(event.data&&event.data.type==='film-overrides'){
            setTimeout(function(){
              var title=document.getElementById('title'),style=getComputedStyle(title);
              parent.postMessage({type:'scene-snapshot',text:title.textContent,color:style.color,
                left:style.left,fontSize:style.fontSize,frameTime:document.body.dataset.frameTime},'*');
            },0);
          }
        });
        </script></body></html>""",
        "film-test",
        "scenes/title.html",
    )
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True, args=["--no-sandbox"])
        page = browser.new_page()
        page.set_content("""<!doctype html><html><body>
          <iframe id="scene" sandbox="allow-scripts"></iframe>
          <script>
            window.__selection = null;
            window.__frameReply = null;
            window.__snapshot = null;
            window.__dragEnd = null;
            window.__overrideWarning = null;
            var frame = document.getElementById('scene');
            window.addEventListener('message', function (event) {
              if (event.source !== frame.contentWindow || !event.data) return;
              if (event.data.type === 'film-element-selected') window.__selection = event.data;
              if (event.data.type === 'film-frame:ready') window.__frameReply = event.data;
              if (event.data.type === 'scene-snapshot') window.__snapshot = event.data;
              if (event.data.type === 'film-element-drag-end') window.__dragEnd = event.data;
              if (event.data.type === 'film-override-warning') window.__overrideWarning = event.data;
            });
            frame.addEventListener('load', function () {
              frame.contentWindow.postMessage({type:'film-inspect', enabled:true}, '*');
              frame.contentWindow.postMessage({type:'film-frame', time:2.5, frame:4}, '*');
            });
          </script>
        </body></html>""")
        page.locator("#scene").evaluate("(frame, source) => { frame.srcdoc = source; }", scene)
        page.wait_for_function("window.__frameReply !== null", timeout=10000)
        page.frame_locator("#scene").locator("#title").click()
        page.wait_for_function("window.__selection !== null", timeout=10000)
        selection = page.evaluate("window.__selection")
        assert selection["selector"] == "#title"
        assert selection["textEditable"] is True
        assert selection["tag"] == "h1"
        assert selection["rect"]["width"] > 0

        # A pointer gesture over the selected HTML element must produce a
        # persistent move/resize proposal rather than only a selection outline.
        box = page.frame_locator("#scene").locator("#title").bounding_box()
        assert box and box["width"] > 0 and box["height"] > 0
        start_x = box["x"] + box["width"] / 2
        start_y = box["y"] + box["height"] / 2
        page.mouse.move(start_x, start_y)
        page.mouse.down()
        page.mouse.move(start_x + 40, start_y + 25, steps=4)
        page.mouse.up()
        page.wait_for_function("window.__dragEnd !== null", timeout=10000)
        drag_end = page.evaluate("window.__dragEnd")
        assert drag_end["styles"]["position"] == "fixed"
        assert drag_end["styles"]["left"] == "52px"
        assert drag_end["styles"]["top"] == "40px"

        page.evaluate("""() => document.getElementById('scene').contentWindow.postMessage({
          type:'film-overrides',
          overrides:[{selector:'#title',text:'Edited title',style:{
            color:'#ff0000',position:'absolute',left:'40px',top:'30px',width:'250px',height:'44px',fontSize:'32px'
          }}]
        }, '*')""")
        page.wait_for_function("window.__snapshot !== null", timeout=10000)
        snapshot = page.evaluate("window.__snapshot")
        assert snapshot["text"] == "Edited title"
        assert snapshot["color"] == "rgb(255, 0, 0)"
        assert snapshot["left"] == "40px"
        assert snapshot["fontSize"] == "32px"
        assert snapshot["frameTime"] == "2.5"

        # Invalid CSS selectors and selectors with no target are errors, not silent no-ops.
        page.evaluate("""() => {
          window.__frameReply = null;
          document.getElementById('scene').contentWindow.postMessage({
            type:'film-frame', time:2.5, frame:5,
            overrides:[{selector:'[', text:'must not silently disappear'}]
          }, '*');
        }""")
        page.wait_for_function("window.__frameReply && window.__frameReply.frame === 5", timeout=10000)
        invalid_selector = page.evaluate("window.__frameReply")
        assert invalid_selector["error"]
        assert "CSS selector 无效" in invalid_selector["error"]

        page.evaluate("""() => {
          window.__frameReply = null;
          document.getElementById('scene').contentWindow.postMessage({
            type:'film-frame', time:2.5, frame:6,
            overrides:[{selector:'#does-not-exist', text:'must not silently disappear'}]
          }, '*');
        }""")
        page.wait_for_function("window.__frameReply && window.__frameReply.frame === 6", timeout=10000)
        missing_target = page.evaluate("window.__frameReply")
        assert missing_target["error"]
        assert "没有匹配到场景元素" in missing_target["error"]

        # An old non-selector record is preserved but produces a visible warning.
        page.evaluate("""() => {
          window.__frameReply = null;
          window.__overrideWarning = null;
          document.getElementById('scene').contentWindow.postMessage({
            type:'film-frame', time:2.5, frame:7,
            overrides:[{n:'.legacy-title', t:'legacy text'}]
          }, '*');
        }""")
        page.wait_for_function("window.__overrideWarning !== null", timeout=10000)
        warning = page.evaluate("window.__overrideWarning")
        assert "不含 selector" in warning["warning"]
        page.wait_for_function("window.__frameReply && window.__frameReply.frame === 7", timeout=10000)
        browser.close()


def test_scene_bridge_rejects_unbounded_request_animation_frame_loops():
    from playwright.sync_api import sync_playwright

    scene = inject_scene_runtime(
        """<!doctype html><html><head></head><body><script>
        window.film = { frame: function (t) {
          function tick() { requestAnimationFrame(tick); }
          requestAnimationFrame(tick);
        }};
        </script></body></html>""",
        "film-test",
        "scenes/loop.html",
    )
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True, args=["--no-sandbox"])
        page = browser.new_page()
        page.set_content("""<!doctype html><html><body>
          <iframe id="scene" sandbox="allow-scripts"></iframe>
          <script>
            window.__reply = null;
            var frame = document.getElementById('scene');
            window.addEventListener('message', function (event) {
              if (event.source === frame.contentWindow && event.data
                  && event.data.type === 'film-frame:ready') window.__reply = event.data;
            });
            frame.addEventListener('load', function () {
              frame.contentWindow.postMessage({type:'film-frame',time:1,frame:3}, '*');
            });
          </script>
        </body></html>""")
        page.locator("#scene").evaluate("(frame, source) => { frame.srcdoc = source; }", scene)
        page.wait_for_function("window.__reply !== null", timeout=10000)
        reply = page.evaluate("window.__reply")
        assert reply["supported"] is True
        assert "超过 8 轮" in reply["error"]
        browser.close()


def test_preview_seeks_are_coalesced_and_exact_frame_requests_are_serialized():
    from playwright.sync_api import sync_playwright

    scene = inject_scene_runtime(
        """<!doctype html><html><head></head><body><script>
        window.__drawing = false;
        window.__overlap = false;
        window.film = {frame: async function(t) {
          if (window.__drawing) window.__overlap = true;
          window.__drawing = true;
          await new Promise(function(resolve) { setTimeout(resolve, 30); });
          document.body.dataset.lastFrame = String(t);
          window.__drawing = false;
          parent.postMessage({type:'scene-drew',time:t,overlap:window.__overlap}, '*');
        }};
        </script></body></html>""",
        "film-test",
        "scenes/async.html",
    )
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True, args=["--no-sandbox"])
        page = browser.new_page()
        page.set_content("""<!doctype html><html><body>
          <iframe id="scene" sandbox="allow-scripts"></iframe>
          <script>
            window.__draws = [];
            window.__acks = [];
            var frame = document.getElementById('scene');
            window.addEventListener('message', function(event) {
              if (event.source !== frame.contentWindow || !event.data) return;
              if (event.data.type === 'scene-drew') window.__draws.push(event.data);
              if (event.data.type === 'film-frame:ready') window.__acks.push(event.data);
            });
            frame.addEventListener('load', function() {
              frame.contentWindow.postMessage({type:'film-time',time:1}, '*');
              setTimeout(function() {
                frame.contentWindow.postMessage({type:'film-time',time:2}, '*');
                frame.contentWindow.postMessage({type:'film-time',time:3}, '*');
                frame.contentWindow.postMessage({type:'film-frame',time:9,frame:17}, '*');
              }, 1);
            });
          </script>
        </body></html>""")
        page.locator("#scene").evaluate("(frame, source) => { frame.srcdoc = source; }", scene)
        page.wait_for_function("window.__acks.some(item => item.frame === 17)", timeout=15000)
        draws = page.evaluate("window.__draws")
        acknowledgements = page.evaluate("window.__acks")
        exact = next(item for item in acknowledgements if item["frame"] == 17)
        assert exact["time"] == 9
        assert exact["supported"] is True
        assert exact["error"] is None
        assert draws
        assert all(item["overlap"] is False for item in draws)
        assert draws[-1]["time"] == 9
        browser.close()

def test_inspect_ready_errors_are_forwarded_to_the_studio():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    runtime = (root / "webui" / "static" / "js" / "film-runtime.js").read_text(encoding="utf-8")
    studio = (root / "webui" / "static" / "js" / "film-studio.js").read_text(encoding="utf-8")
    assert "error:typeof message.error==='string'?message.error.slice(0,1000):''" in runtime
    assert "message.enabled===false" in studio
    assert "绘制队列未能完成" in studio


def test_scene_root_relative_media_paths_are_rewritten_inside_project_boundary():
    source = '''<!doctype html><html><head>
<link rel="stylesheet" href="/assets/css/theme.css">
<style>.hero{background-image:url('/assets/images/hero.webp')}</style>
</head><body><img src="/assets/images/logo.png"></body></html>'''
    result = inject_scene_runtime(source, "film-test", "scenes/title.html")
    assert 'href="/api/editor/film/media?project_id=film-test&amp;src=assets%2Fcss%2Ftheme.css"' in result
    assert 'src="/api/editor/film/media?project_id=film-test&amp;src=assets%2Fimages%2Flogo.png"' in result
    assert "url('/api/editor/film/media?project_id=film-test&src=assets%2Fimages%2Fhero.webp')" in result


def test_frame_readiness_scans_pseudo_element_css_image_resources():
    from pathlib import Path

    source = (Path(__file__).resolve().parents[1] / "video_director" / "film_scene_runtime.py").read_text(encoding="utf-8")
    assert "['', '::before', '::after', '::marker'].forEach(function (pseudo)" in source
    assert "window.getComputedStyle(element, pseudo)" in source
    assert "CSS 图片资源加载失败" in source
    assert "CSS 图片资源等待超过 12 秒" in source


def test_scene_css_resource_promises_are_cached_across_output_frames():
    source = (Path(__file__).resolve().parents[1] / "video_director" / "film_scene_runtime.py").read_text(encoding="utf-8")
    assert "window.__filmCssResourcePromises" in source
    assert "waits.push(cssResourcePromises[url]);" in source
    assert "cssResourcePromises[url] = new Promise(function (resolve, reject)" in source


def test_scene_css_resource_cache_is_owned_by_a_plain_object():
    source = (Path(__file__).resolve().parents[1] / "video_director" / "film_scene_runtime.py").read_text(encoding="utf-8")
    assert "var cssResourcePromises = window.__filmCssResourcePromises;" in source
    assert "typeof cssResourcePromises !== 'object' || Array.isArray(cssResourcePromises)" in source
    assert "window.__filmCssResourcePromises = cssResourcePromises;" in source



def test_override_metadata_failures_are_reported_instead_of_silently_dropped():
    from pathlib import Path

    bridge = (Path(__file__).resolve().parents[1] / "video_director" / "film_scene_runtime.py").read_text(encoding="utf-8")
    outer_runtime = (Path(__file__).resolve().parents[1] / "webui" / "static" / "js" / "film-runtime.js").read_text(encoding="utf-8")
    studio = (Path(__file__).resolve().parents[1] / "webui" / "static" / "js" / "film-studio.js").read_text(encoding="utf-8")
    parser = bridge[bridge.index("function parseOverrides"):bridge.index("function styleValueAllowed")]
    apply = bridge[bridge.index("function applyOverrides"):bridge.index("function safeSelectorPart")]
    assert "throw new Error('overrides 不是有效 JSON：" in parser
    assert "遗留记录不含 selector" in parser
    assert "querySelectorAll(item.selector)" in apply
    assert "overrides CSS selector 无效" in apply
    assert "overrides CSS selector 没有匹配到场景元素" in apply
    assert "styleValueAllowed(key, value)" in apply
    assert "'film-override-warning':'film-runtime:override-warning'" in outer_runtime
    assert "HTML 镜头 overrides 提示：" in studio


def test_scene_frame_primitives_repeat_for_the_same_requested_time():
    """A repeated exact frame must see the same controlled clock and random stream."""
    from playwright.sync_api import sync_playwright

    scene = inject_scene_runtime(
        """<!doctype html><html><head></head><body><script>
        window.film = {frame:function(t) {
          var fingerprint = {
            time:t,
            dateNow:Date.now(),
            dateValue:new Date().getTime(),
            performanceNow:performance.now(),
            random:[Math.random(),Math.random(),Math.random()]
          };
          document.body.dataset.fingerprint = JSON.stringify(fingerprint);
          parent.postMessage({type:'scene-drew',fingerprint:fingerprint}, '*');
        }};
        </script></body></html>""",
        "film-test",
        "scenes/repeatable.html",
    )
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True, args=["--no-sandbox"])
        page = browser.new_page()
        page.set_content("""<!doctype html><html><body>
          <iframe id="scene" sandbox="allow-scripts"></iframe>
          <script>
            window.__draws = [];
            window.__acks = [];
            var frame = document.getElementById('scene');
            window.addEventListener('message', function(event) {
              if (event.source !== frame.contentWindow || !event.data) return;
              if (event.data.type === 'scene-drew') window.__draws.push(event.data.fingerprint);
              if (event.data.type === 'film-frame:ready') window.__acks.push(event.data);
            });
            frame.addEventListener('load', function() {
              frame.contentWindow.postMessage({type:'film-frame',time:2.75,frame:1}, '*');
            });
          </script>
        </body></html>""")
        page.locator("#scene").evaluate("(frame, source) => { frame.srcdoc = source; }", scene)
        page.wait_for_function("window.__acks.some(item => item.frame === 1)", timeout=15000)
        first_ack = page.evaluate("window.__acks.find(item => item.frame === 1)")
        assert first_ack["supported"] is True
        assert first_ack["error"] is None

        page.evaluate("""() => document.getElementById('scene').contentWindow.postMessage(
          {type:'film-frame',time:2.75,frame:2}, '*')""")
        page.wait_for_function("window.__acks.some(item => item.frame === 2)", timeout=15000)
        second_ack = page.evaluate("window.__acks.find(item => item.frame === 2)")
        assert second_ack["supported"] is True
        assert second_ack["error"] is None

        draws = page.evaluate("window.__draws")
        assert len(draws) == 2
        assert draws[0] == draws[1]
        assert draws[0]["time"] == 2.75
        assert draws[0]["dateNow"] == 1767225600000 + 2750
        assert draws[0]["dateValue"] == draws[0]["dateNow"]
        assert draws[0]["performanceNow"] == 2750
        assert len(set(draws[0]["random"])) == 3
        browser.close()


def test_srcset_candidates_are_rewritten_and_descriptors_are_preserved():
    source = (
        '<html><body><img srcset="../assets/one.png 1x, ../assets/two.png 2x, '
        'https://example.com/remote.png 3x, data:image/png;base64,AA 1x"></body></html>'
    )
    result = inject_scene_runtime(source, "film-test", "scenes/title.html")
    assert (
        'srcset="/api/editor/film/media?project_id=film-test&amp;src=assets%2Fone.png 1x, '
        '/api/editor/film/media?project_id=film-test&amp;src=assets%2Ftwo.png 2x, '
        'https://example.com/remote.png 3x, data:image/png;base64,AA 1x"'
    ) in result


def test_image_set_bare_string_and_url_forms_are_rewritten():
    source = (
        '.a{background-image:image-set("assets/a.png" 1x, url("assets/b.png") 2x)}'
        '.b{background:-webkit-image-set("assets/c.png" 1x, url(assets/d.png) 2x)}'
    )
    result = inject_scene_css(source, "film-test", "scenes/css/theme.css", "/media")
    assert "url('/media?project_id=film-test&src=scenes%2Fcss%2Fassets%2Fa.png') 1x" in result
    assert "url('/media?project_id=film-test&src=scenes%2Fcss%2Fassets%2Fb.png') 2x" in result
    assert "url('/media?project_id=film-test&src=scenes%2Fcss%2Fassets%2Fc.png') 1x" in result
    assert "url('/media?project_id=film-test&src=scenes%2Fcss%2Fassets%2Fd.png') 2x" in result


def test_navigation_links_and_script_text_are_left_untouched():
    source = (
        '<html><body><a href="page.html">next</a>'
        '<script>var asset = "assets/script.png";</script>'
        '<img src="assets/logo.png"></body></html>'
    )
    result = inject_scene_runtime(source, "film-test", "scenes/title.html")
    assert 'href="page.html"' in result
    assert 'var asset = "assets/script.png";' in result
    assert 'src="/api/editor/film/media?project_id=film-test&amp;src=scenes%2Fassets%2Flogo.png"' in result


def test_a_rewritten_route_is_never_rewritten_again():
    css = '.a{background:url("assets/bg.png")}'
    once = inject_scene_css(css, "film-test", "scenes/theme.css")
    assert inject_scene_css(once, "film-test", "scenes/theme.css") == once

    first = inject_scene_runtime(
        '<img src="assets/logo.png">', "film-test", "scenes/title.html")
    second = inject_scene_runtime(first, "film-test", "scenes/title.html")
    assert "src=scenes%2Fassets%2Flogo.png" in second
    assert "resource_query=" not in second
    assert second.count("src=scenes%2Fassets%2Flogo.png") == 1


def test_rewritten_scene_fetches_srcset_and_image_set_from_the_media_route():
    import base64
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from urllib.parse import parse_qs, urlsplit

    from playwright.sync_api import sync_playwright

    png = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNgYAAAAAMAASsJTYQAAAAASUVORK5CYII="
    )
    scene = inject_scene_runtime(
        """<!doctype html><html><head><style>
        #bg{width:20px;height:20px;background-image:-webkit-image-set("assets/bg.png" 1x)}
        </style></head><body><img id="photo" srcset="assets/photo.png 1x"
        width="20" height="20"><div id="bg"></div></body></html>""",
        "film-test",
        "scenes/title.html",
        "/media",
    )
    served: list[str] = []
    lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            parts = urlsplit(self.path)
            if parts.path == "/":
                body = scene.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if parts.path == "/media":
                src = (parse_qs(parts.query).get("src") or [""])[0]
                with lock:
                    served.append(src)
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Content-Length", str(len(png)))
                self.end_headers()
                self.wfile.write(png)
                return
            self.send_error(404)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}/"
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True, args=["--no-sandbox"])
            page = browser.new_page()
            page.goto(url, wait_until="networkidle")
            page.wait_for_function(
                "document.images[0] && document.images[0].complete", timeout=10000)
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    with lock:
        fetched = set(served)
    assert "scenes/assets/photo.png" in fetched
    assert "scenes/assets/bg.png" in fetched


def test_runtime_rewrite_with_many_references_is_idempotent():
    """A second pass must not corrupt route URLs at 10+ references."""
    import re

    source = "<html><body>" + "".join(
        f'<img src="img/{index}.png">' for index in range(12)) + "</body></html>"
    once = inject_scene_runtime(source, "p", "scenes/a.html", "/media")
    first_urls = re.findall(r'src="([^"]+)"', once)
    twice = inject_scene_runtime(once, "p", "scenes/a.html", "/media")
    second_urls = re.findall(r'src="([^"]+)"', twice)
    assert first_urls == second_urls
    assert len(first_urls) == 12
    assert all("src=scenes%2Fimg%2F" in url for url in first_urls)
    assert "1.png0" not in twice
    assert "1.png1" not in twice
