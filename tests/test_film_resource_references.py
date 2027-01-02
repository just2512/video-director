"""Contract tests for the shared resource-reference grammar.

These pin the frozen interface used by film_scene_runtime,
film_resource_snapshot, film_dependency_closure and history_render_snapshot.
"""
from __future__ import annotations

import html as html_lib
import re
import tracemalloc

import pytest

from video_director import film_resource_references as refs

_HTML = """<!doctype html><html><head>
<link rel="stylesheet" href="../css/main.css">
<style>.hero{background:url("../img/bg.png")}
.icon{background-image:image-set("../img/icon.png" 1x, url('../img/icon2x.png') 2x)}
.legacy{-webkit-image-set:url('../img/legacy.png') 1x}</style>
</head><body>
<a href="../nav/page.html">navigation is not a dependency</a>
<script>var src = "../img/from-script.png";</script>
<img id="photo" src="../img/photo.jpg" data-src="../img/lazy.png"
     srcset="../img/photo.jpg 1x, ../img/photo2x.jpg 2x">
<video poster="../img/poster.jpg"><source src="../media/clip.mp4"></video>
<object data="../obj/figure.svg"></object>
<img src="https://cdn.example.com/remote.png">
<img src="data:image/png;base64,AAAA,BBBB">
</body></html>"""


def _values(references, kind):
    return {reference.value for reference in references if reference.kind == kind}


def test_html_discovery_is_tag_aware_and_covers_srcset_and_object_data():
    discovery = refs.discover_html(_HTML, "scenes/a.html")
    attributes = {reference.value for reference in discovery.references
                  if reference.kind == "attribute"}
    assert attributes == {
        "../css/main.css", "../img/photo.jpg", "../img/lazy.png",
        "../img/poster.jpg", "../media/clip.mp4", "../obj/figure.svg",
        "https://cdn.example.com/remote.png",
        "data:image/png;base64,AAAA,BBBB",
    }
    assert _values(discovery.references, "srcset") == {
        "../img/photo.jpg", "../img/photo2x.jpg"}
    assert _values(discovery.references, "image_set") == {
        "../img/icon.png", "../img/icon2x.png"}
    css_urls = _values(discovery.references, "css_url")
    assert {"../img/bg.png", "../img/legacy.png"} <= css_urls
    # Navigation and script text are deliberately excluded.
    assert "../nav/page.html" not in {r.value for r in discovery.references}
    assert "../img/from-script.png" not in {r.value for r in discovery.references}


def test_base_href_is_reported_not_silently_applied():
    discovery = refs.discover_html(
        '<html><head><base href="../elsewhere/"></head><body>'
        '<img src="a.png"></body></html>', "scenes/a.html")
    assert discovery.base_href == "../elsewhere/"


def test_srcset_parser_keeps_data_url_commas_and_descriptors():
    candidates = refs.parse_srcset(
        "../a.png 1x, data:image/png;base64,AA,BB 2x, ../b.png 100w")
    assert candidates == [
        ("../a.png", "1x"),
        ("data:image/png;base64,AA,BB", "2x"),
        ("../b.png", "100w"),
    ]


def test_image_set_parser_supports_url_and_bare_string_forms():
    assert refs.parse_image_set(
        'url("../a.png") 1x, "b.png" 2x, url(c.png) type("image/webp")'
    ) == [
        ("../a.png", "1x"),
        ("b.png", "2x"),
        ("c.png", 'type("image/webp")'),
    ]


def test_classification_matrix():
    def classify(value, protocol_relative="external"):
        return refs.classify_reference(
            value, "p1", "scenes/a.html", "/media",
            protocol_relative=protocol_relative)

    assert classify("../img/a.png") == ("local", "img/a.png")
    assert classify("/assets/root.png") == ("local", "assets/root.png")
    assert classify("img/my%20photo.png") == ("local", "scenes/img/my photo.png")
    assert classify("#fragment") is None
    assert classify("") is None
    assert classify("https://cdn.example.com/x.png")[0] == "external"
    assert classify("data:image/png;base64,AA")[0] == "external"
    assert classify("blob:abc")[0] == "external"
    assert classify("//cdn.example.com/x.png")[0] == "external"
    assert classify("//cdn.example.com/x.png", "unsafe")[0] == "unsafe"
    assert classify("..\\..\\secret.png")[0] == "unsafe"
    assert classify("C:/Windows/win.ini")[0] == "unsafe"
    assert classify("file:///etc/passwd")[0] == "unsafe"
    assert classify("../../outside.png")[0] == "unresolved"


def test_css_rewrite_covers_import_url_and_image_set_once():
    source = ('@import "theme.css"; .a{background:url("../img/a.png")}'
              '.b{background:image-set("../img/b.png" 1x, url(\'../img/c.png\') 2x)}'
              '.c{background:url("https://cdn.example.com/x.png")}')
    result = refs.rewrite_css(source, "p1", "scenes/a.html", "/media")
    assert "@import url('/media?project_id=p1&src=scenes%2Ftheme.css')" in result
    assert "url('/media?project_id=p1&src=img%2Fa.png')" in result
    assert "image-set(url('/media?project_id=p1&src=img%2Fb.png') 1x, " \
           "url('/media?project_id=p1&src=img%2Fc.png') 2x)" in result
    assert "https://cdn.example.com/x.png" in result
    # A rewritten route must never be rewritten a second time: exactly four
    # references (import + three local images) produce four routes.
    assert result.count("/media?project_id=p1") == 4


def test_html_rewrite_skips_navigation_and_script_text():
    result = refs.rewrite_html(_HTML, "p1", "scenes/a.html", "/media")
    assert "../nav/page.html" in result
    assert "../img/from-script.png" in result
    assert 'src="/media?project_id=p1&amp;src=img%2Fphoto.jpg"' in result
    assert 'srcset="/media?project_id=p1&amp;src=img%2Fphoto.jpg 1x, ' \
           '/media?project_id=p1&amp;src=img%2Fphoto2x.jpg 2x"' in result
    assert "url('/media?project_id=p1&src=img%2Fbg.png')" in result
    assert "url('/media?project_id=p1&src=img%2Ficon.png') 1x" in result
    assert "https://cdn.example.com/remote.png" in result
    assert "data:image/png;base64,AAAA,BBBB" in result


def test_srcset_rewrite_preserves_descriptors_query_and_fragment():
    value = "../img/a.png?v=2#t=0,1 1x, ../img/b.png 2x"
    result = refs.rewrite_srcset(value, "p1", "scenes/a.html", "/media")
    assert "src=img%2Fa.png" in result
    assert "resource_query=v%3D2" in result
    assert "#t=0,1" in result
    assert " 1x" in result and result.endswith(" 2x")


# ------------------------------------------------------- HTML edge behaviour


def test_html_multiline_unquoted_uppercase_and_gt_inside_quotes():
    source = (
        '<IMG\n  SRC = ../img/a.png\n  data-src=\'../img/b.png\'\n'
        '  alt="x > y"\n  srcset="../img/a.png 1x,../img/a2.png 2x">\n'
        '<img title=\'x>y\' src=../img/c.png alt=x>'
    )
    discovery = refs.discover_html(source, "scenes/a.html")
    attributes = [(reference.value, reference.attribute)
                  for reference in discovery.references
                  if reference.kind == "attribute"]
    assert attributes == [
        ("../img/a.png", "src"),
        ("../img/b.png", "data-src"),
        ("../img/c.png", "src"),
    ]
    # No whitespace after the srcset comma still yields two candidates.
    assert _values(discovery.references, "srcset") == {
        "../img/a.png", "../img/a2.png"}

    result = refs.rewrite_html(source, "p1", "scenes/a.html", "/media")
    assert "SRC = /media?project_id=p1&amp;src=img%2Fa.png" in result
    assert "data-src='/media?project_id=p1&amp;src=img%2Fb.png'" in result
    assert 'alt="x > y"' in result
    assert "title='x>y'" in result
    assert "src=/media?project_id=p1&amp;src=img%2Fc.png" in result
    assert "src=img%2Fa2.png 2x" in result


def test_html_comments_and_raw_text_cdata_are_not_references():
    source = (
        '<!-- <img src="../comment.png"> -->'
        '<script><img src="../script-fake.png"></script>'
        '<style><img src="../style-fake.png"></style>'
        '<textarea><img src="../textarea-fake.png"></textarea>'
        '<img src="../real.png">'
    )
    assert [reference.value for reference in refs.discover_html(
        source, "scenes/a.html").references] == ["../real.png"]

    result = refs.rewrite_html(source, "p1", "scenes/a.html", "/media")
    assert "../comment.png" in result
    assert "../script-fake.png" in result
    assert "../style-fake.png" in result
    assert "../textarea-fake.png" in result
    assert 'src="/media?project_id=p1&amp;src=real.png"' in result
    assert result.count("/media?project_id=p1") == 1


def test_html_style_lookalike_inside_script_string_or_comment_is_untouched():
    script = ('<script>var s = "<style>a{background:url(../img/x.png)}</style>";'
              '</script><img src="../ok.png">')
    script_result = refs.rewrite_html(script, "p1", "scenes/a.html", "/media")
    assert "url(../img/x.png)" in script_result
    assert 'src="/media?project_id=p1&amp;src=ok.png"' in script_result

    comment = ('<!-- <style>a{background:url(../img/x.png)}</style> -->'
               '<img src="../ok.png">')
    comment_result = refs.rewrite_html(comment, "p1", "scenes/a.html", "/media")
    assert "url(../img/x.png)" in comment_result
    assert 'src="/media?project_id=p1&amp;src=ok.png"' in comment_result


def test_html_style_element_character_references_are_decoded():
    source = '<style>.x{background:url(&quot;../img/a.png&quot;)}</style>'
    discovery = refs.discover_html(source, "scenes/a.html")
    assert [(reference.value, reference.kind)
            for reference in discovery.references] == [("../img/a.png", "css_url")]
    assert ("url('/media?project_id=p1&src=img%2Fa.png')"
            in refs.rewrite_html(source, "p1", "scenes/a.html", "/media"))


def test_html_navigation_base_and_comment_targets_are_excluded():
    source = (
        '<base href="../root/"><base href="../second/">'
        '<a href="../nav/a.html">a</a>'
        '<area href="../nav/b.html">'
        '<form action="../nav/c"></form>'
        '<img src="../img/a.png">'
    )
    discovery = refs.discover_html(source, "scenes/a.html")
    assert [reference.value for reference in discovery.references] == ["../img/a.png"]
    # The first <base> wins and is reported, never silently applied.
    assert discovery.base_href == "../root/"
    result = refs.rewrite_html(source, "p1", "scenes/a.html", "/media")
    assert "../nav/a.html" in result
    assert "../nav/b.html" in result
    assert "../nav/c" in result
    assert "../root/" in result


def test_html_every_resource_attribute_per_tag_is_discovered():
    source = (
        '<audio src="../a.mp3"></audio><embed src="../e.svg">'
        '<iframe src="../f.html"></iframe>'
        '<svg><image href="../i.png" xlink:href="../i2.png"/>'
        '<use href="../u.svg" xlink:href="../u2.svg"/></svg>'
        '<input src="../in.png"><link href="../l.css"><object data="../o.svg"></object>'
        '<script src="../s.js"></script><source src="../m.mp4">'
        '<track src="../t.vtt">'
        '<video src="../v.mp4" poster="../p.jpg"></video>'
    )
    discovered = [(reference.value, reference.attribute)
                  for reference in refs.discover_html(source, "scenes/a.html").references]
    assert discovered == [
        ("../a.mp3", "src"), ("../e.svg", "src"), ("../f.html", "src"),
        ("../i.png", "href"), ("../i2.png", "xlink:href"),
        ("../u.svg", "href"), ("../u2.svg", "xlink:href"),
        ("../in.png", "src"), ("../l.css", "href"), ("../o.svg", "data"),
        ("../s.js", "src"), ("../m.mp4", "src"), ("../t.vtt", "src"),
        ("../v.mp4", "src"), ("../p.jpg", "poster"),
    ]
    result = refs.rewrite_html(source, "p1", "scenes/a.html", "/media")
    assert result.count("/media?project_id=p1") == len(discovered)


def test_html_style_attribute_is_discovered_and_escaped_for_each_quote_style():
    source = ('<div style="background:url(../img/a.png)"></div>'
              '<p style=\'background:url("../img/b.png")\'></p>')
    assert _values(refs.discover_html(source, "scenes/a.html").references,
                   "css_url") == {"../img/a.png", "../img/b.png"}
    result = refs.rewrite_html(source, "p1", "scenes/a.html", "/media")
    assert ("style=\"background:url('/media?project_id=p1&amp;src=img%2Fa.png')\""
            in result)
    assert ("style='background:url(&#x27;/media?project_id=p1&amp;src=img%2Fb.png&#x27;)'"
            in result)


def test_html_rewritten_attributes_unescape_to_a_parseable_route():
    source = '<img src="../img/a.png?x=1&amp;y=2">'
    result = refs.rewrite_html(source, "p1", "scenes/a.html", "/media")
    raw_attribute = re.search(r'src="([^"]*)"', result).group(1)
    assert html_lib.unescape(raw_attribute) == (
        "/media?project_id=p1&src=img%2Fa.png&resource_query=x%3D1%26y%3D2")


# --------------------------------------------------------------- srcset edges


def test_srcset_no_space_after_comma_and_repeated_trailing_commas():
    for value in (
        "../a.png 1x,../b.png 2x",
        "../a.png 1x,,,, ../b.png 2x",
        "../a.png 1x, ../b.png 2x,",
        "   ../a.png    1x   ,   ../b.png     2x   ",
    ):
        assert refs.parse_srcset(value) == [("../a.png", "1x"), ("../b.png", "2x")]


def test_srcset_data_only_candidate_is_neither_split_nor_rewritten():
    value = "data:image/png;base64,AA,BB"
    assert refs.parse_srcset(value) == [(value, "")]
    assert refs.rewrite_srcset(value, "p1", "scenes/a.html", "/media") == value


def test_srcset_rewrite_leaves_external_and_data_candidates_untouched():
    value = ("https://x/y.png 1x,data:image/png;base64,AA,BB 2x,"
             "../a.png 100w,")
    result = refs.rewrite_srcset(value, "p1", "scenes/a.html", "/media")
    assert result == ("https://x/y.png 1x, data:image/png;base64,AA,BB 2x, "
                      "/media?project_id=p1&src=a.png 100w")
    assert refs.rewrite_srcset(result, "p1", "scenes/a.html", "/media") == result


# ------------------------------------------------------------ image-set edges


def test_image_set_nested_parentheses_and_type_descriptors():
    value = ('url("../a.png") 1x, "b.png" 2x, '
             'url("https://x/c.png") type("image/webp"), '
             'url(../d.png) calc(1x + 2dppx)')
    assert refs.parse_image_set(value) == [
        ("../a.png", "1x"),
        ("b.png", "2x"),
        ("https://x/c.png", 'type("image/webp")'),
        ("../d.png", "calc(1x + 2dppx)"),
    ]
    assert refs.rewrite_image_set(value, "p1", "scenes/a.html", "/media") == (
        "url('/media?project_id=p1&src=a.png') 1x, "
        "url('/media?project_id=p1&src=scenes%2Fb.png') 2x, "
        'url("https://x/c.png") type("image/webp"), '
        "url('/media?project_id=p1&src=d.png') calc(1x + 2dppx)")


def test_image_set_external_and_data_options_are_untouched():
    value = 'url("https://x/a.png") 1x, url("data:image/png;base64,AA") 2x'
    assert refs.rewrite_image_set(value, "p1", "scenes/a.html", "/media") == value


def test_image_set_webkit_name_is_preserved_when_rewriting_css():
    result = refs.rewrite_css(
        'a{background:-webkit-image-set(url("../a.png") 1x)}',
        "p1", "scenes/a.html", "/media")
    assert result == (
        "a{background:-webkit-image-set("
        "url('/media?project_id=p1&src=a.png') 1x)}")


# ---------------------------------------------------------------- CSS edges


def test_css_import_quote_and_url_forms_keep_media_queries_and_rewrite_once():
    source = ('@import "theme.css" screen;\n'
              '@import url(print.css) print;\n'
              '@import url("nested/other.css");')
    result = refs.rewrite_css(source, "p1", "scenes/sub/a.css", "/media")
    assert result == (
        "@import url('/media?project_id=p1&src=scenes%2Fsub%2Ftheme.css') screen;\n"
        "@import url('/media?project_id=p1&src=scenes%2Fsub%2Fprint.css') print;\n"
        "@import url('/media?project_id=p1&src=scenes%2Fsub%2Fnested%2Fother.css');")
    assert result.count("/media?project_id=p1") == 3


def test_css_rewrite_is_idempotent_and_never_rewrites_a_route_twice():
    source = '@import "theme.css"; a{background:url(../img/a.png)}'
    once = refs.rewrite_css(source, "p1", "scenes/a.html", "/media")
    assert once.count("/media?project_id=p1") == 2
    assert refs.rewrite_css(once, "p1", "scenes/a.html", "/media") == once
    assert refs.rewrite_srcset(
        refs.rewrite_srcset("../a.png 1x,../b.png 2x", "p1", "scenes/a.html", "/media"),
        "p1", "scenes/a.html", "/media") == refs.rewrite_srcset(
        "../a.png 1x,../b.png 2x", "p1", "scenes/a.html", "/media")


def test_css_resolution_nested_root_percent_space_and_internal_dotdot():
    source = ('a{background:url(../img/x.png)}'
              'b{background:url(./y.png)}'
              'c{background:url(/root/z.png)}'
              'd{background:url(../../up.png)}'
              'e{background:url(img/my%20photo.png)}'
              'f{background:url(../sub/../fold.png)}')
    result = refs.rewrite_css(source, "p1", "scenes/sub/a.css", "/media")
    assert "src=scenes%2Fimg%2Fx.png" in result
    assert "src=scenes%2Fsub%2Fy.png" in result
    assert "src=root%2Fz.png" in result
    assert "src=up.png" in result
    assert "src=scenes%2Fsub%2Fimg%2Fmy%20photo.png" in result
    assert "src=scenes%2Ffold.png" in result


def test_css_urls_inside_comments_and_strings_are_ignored():
    source = ('/* url(../img/c.png) @import "../img/i.css"; */ '
              'a{content:"url(../img/s.png)";background:url(../img/a.png)}')
    discovered = refs.discover_css(source, "scenes/a.html")
    assert [(reference.value, reference.kind) for reference in discovered] == [
        ("../img/a.png", "css_url")]
    result = refs.rewrite_css(source, "p1", "scenes/a.html", "/media")
    # Comment bytes and ordinary string bytes stay exactly as written; only the
    # real url() declaration is rewritten.
    assert result == (
        "/* url(../img/c.png) @import \"../img/i.css\"; */ "
        "a{content:\"url(../img/s.png)\";"
        "background:url('/media?project_id=p1&src=img%2Fa.png')}")
    assert refs.rewrite_css(result, "p1", "scenes/a.html", "/media") == result


def test_css_comments_strings_escaped_quotes_and_nested_parentheses():
    source = (
        '/* @import "fake.css"; url(../img/comment.png) */'
        'a{content:"escaped \\" url(../img/string.png) \\"";'
        'background:url("../img/a(1).png")}'
        'b{background:image-set(/* url(../img/fake.png), */ '
        'url("../img/real.png") 1x, "bare.png" 2x)}'
        '@import "theme.css";')
    discovered = refs.discover_css(source, "scenes/a.css")
    assert [(reference.value, reference.kind) for reference in discovered] == [
        ("../img/a(1).png", "css_url"),
        ("../img/real.png", "image_set"),
        ("bare.png", "image_set"),
        ("theme.css", "css_import"),
    ]
    rewritten = refs.rewrite_css(source, "p1", "scenes/a.css", "/media")
    assert '/* @import "fake.css"; url(../img/comment.png) */' in rewritten
    assert '"escaped \\" url(../img/string.png) \\""' in rewritten
    assert '/* url(../img/fake.png), */' in rewritten
    assert "src=img%2Fa%281%29.png" in rewritten
    assert "src=img%2Freal.png" in rewritten
    assert "src=scenes%2Fbare.png" in rewritten
    assert "src=scenes%2Ftheme.css" in rewritten
    assert rewritten.count("/media?project_id=p1") == 4
    assert refs.rewrite_css(rewritten, "p1", "scenes/a.css", "/media") == rewritten


def test_css_unclosed_comment_or_string_hides_later_urls_without_crashing():
    assert refs.discover_css('/* url(../img/a.png)', "scenes/a.css") == []
    assert refs.discover_css('a{content:"url(../img/a.png)}', "scenes/a.css") == []
    assert refs.rewrite_css(
        '/* url(../img/a.png)', "p1", "scenes/a.css", "/media"
    ) == '/* url(../img/a.png)'


def test_js_scanner_ignores_comments_strings_templates_and_regex_fakes():
    source = (
        '// import "./line-comment.js";\n'
        '/* import "./block-comment.js"; */\n'
        'const a = "import \'./string.js\'";\n'
        'const b = \'export { x } from "./string-export.js"\'; '
        'const c = `import "./template.js"; ${"import \'./nested.js\'"} `;\n'
        'const re = /import "fake-regex.js"/;\n'
        'import "./side-effect.js";\n'
        'import def, * as ns from "./static.js";\n'
        'import { a as b } from "./named.js";\n'
        'export { x } from "./reexport.js";\n'
        'export * from "./star.js";\n'
        'async function load() {\n'
        '  const mod = await import("./dynamic.js");\n'
        '  const url = new URL("./asset.png", import.meta.url);\n'
        '}\n')
    assert [reference.value for reference in refs.discover_js(
        source, "app/main.js")] == [
        "./side-effect.js", "./static.js", "./named.js",
        "./reexport.js", "./star.js", "./dynamic.js", "./asset.png"]


def test_js_scanner_handles_escaped_quotes_clause_comments_and_properties():
    source = (
        'const s = "not \\" import from \\" ./fake.js";\n'
        '// import("./comment.js")\n'
        '/* import "./block.js" */\n'
        'import /* c */ {\n  a, // keep\n  from as f\n} from "./real.js";\n'
        'obj.import("./property.js");\n'
        'const d = import(/* webpackChunkName: "x" */ "./dyn.js");\n'
        'new URL("./a.png", import.meta.url);\n')
    assert [reference.value for reference in refs.discover_js(
        source, "app/main.js")] == ["./real.js", "./dyn.js", "./a.png"]


# ------------------------------------------------------- classification edges


def _classify(value, protocol_relative="external"):
    return refs.classify_reference(
        value, "p1", "scenes/a.html", "/media",
        protocol_relative=protocol_relative)


def test_classify_local_root_relative_percent_decoded_and_dot_segments():
    assert _classify("../img/a.png") == ("local", "img/a.png")
    assert _classify("./sub/../img/a.png") == ("local", "scenes/img/a.png")
    assert _classify("/assets/root.png") == ("local", "assets/root.png")
    assert _classify("img/my%20photo.png") == ("local", "scenes/img/my photo.png")


def test_classify_fragment_and_empty_values_are_not_references():
    assert _classify("#fragment") is None
    assert _classify("#") is None
    assert _classify("") is None
    assert _classify("   ") is None


def test_classify_external_schemes():
    for value in ("http://cdn/x.png", "https://cdn/x.png",
                  "data:image/png;base64,AA", "blob:abc",
                  "javascript:alert(1)"):
        assert _classify(value) == ("external", value)


def test_classify_protocol_relative_policy_and_validation():
    assert _classify("//cdn.example.com/x.png") == (
        "external", "//cdn.example.com/x.png")
    assert _classify("//cdn.example.com/x.png", "unsafe") == (
        "unsafe", "//cdn.example.com/x.png")
    with pytest.raises(ValueError):
        _classify("x.png", "whatever")


def test_classify_unsafe_backslash_unc_drive_and_file_uri_spellings():
    assert _classify("..\\..\\secret.png") == ("unsafe", "..\\..\\secret.png")
    assert _classify("\\\\server\\share\\x.png") == (
        "unsafe", "\\\\server\\share\\x.png")
    assert _classify("%5C..%5Csecret.png") == ("unsafe", "%5C..%5Csecret.png")
    assert _classify("C:/Windows/win.ini") == ("unsafe", "C:/Windows/win.ini")
    assert _classify("C%3A/Windows/win.ini") == ("unsafe", "C%3A/Windows/win.ini")
    assert _classify("file:///etc/passwd") == ("unsafe", "file:///etc/passwd")
    assert _classify("FILE:///etc/passwd") == ("unsafe", "FILE:///etc/passwd")


def test_classify_traversal_and_empty_path_are_unresolved():
    assert _classify("../../outside.png") == ("unresolved", "../../outside.png")
    assert _classify("?query=1") == ("unresolved", "?query=1")


# ------------------------------------------------------------ path helpers


def test_asset_url_source_key_and_resolve_local_reference():
    assert refs.asset_url("../img/a.png", "p1", "scenes/a.html", "/media") == (
        "/media?project_id=p1&src=img%2Fa.png")
    assert refs.asset_url("https://x/y.png", "p1", "scenes/a.html", "/media") is None
    assert refs.asset_url("%5C..%5Cx.png", "p1", "scenes/a.html", "/media") is None
    # A renderer route is never treated as a fresh project reference.
    assert refs.asset_url(
        "/media?project_id=p1&src=x.png", "p1", "scenes/a.html", "/media") is None
    assert refs.source_key("scenes/img/my%20photo.png#frag") == (
        "scenes/img/my photo.png")
    assert refs.resolve_local_reference(
        "../img/a.png", "p1", "scenes/a.html", "/media") == "img/a.png"
    assert refs.resolve_local_reference(
        "https://x/y.png", "p1", "scenes/a.html", "/media") is None


def test_discover_references_dispatches_on_suffix():
    assert [reference.value for reference in refs.discover_references(
        "scenes/a.HTML", '<img src="../x.png">')] == ["../x.png"]
    assert [reference.value for reference in refs.discover_references(
        "scenes/a.css", 'a{background:url("../x.png")}')] == ["../x.png"]
    assert [reference.value for reference in refs.discover_references(
        "scenes/a.mjs",
        'import a from "./m.js"; new URL("./a.png", import.meta.url);'
    )] == ["./m.js", "./a.png"]
    assert refs.discover_references("scenes/a.txt", 'url("../x.png")') == []


def test_style_lookalike_inside_raw_text_is_not_a_dependency():
    source = ('<html><body><textarea><style>.x{background:url("../img/t.png")}'
              '</style></textarea><title><img src="../img/title.png"></title>'
              '<img src="../img/real.png"></body></html>')
    discovery = refs.discover_html(source, "scenes/a.html")
    assert {reference.value for reference in discovery.references} == {
        "../img/real.png"}
    rewritten = refs.rewrite_html(source, "p1", "scenes/a.html", "/media")
    assert "../img/t.png" in rewritten
    assert "../img/title.png" in rewritten
    assert "src=img%2Freal.png" in rewritten


def test_resource_snapshot_shares_css_js_and_html_grammar(tmp_path, monkeypatch):
    from video_director.film_resource_snapshot import SceneResourceSnapshot

    storage = tmp_path / "storage"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    root = storage / "p1"
    root.mkdir(parents=True)

    def write(rel: str, data: bytes) -> None:
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    film = (
        '<!doctype html><html><head><meta name="viewport" '
        'content="width=160,height=90"></head><body>'
        '<section id="scene" data-label="scene"><iframe id="scene-frame" '
        'src="scenes/a.html#t=0,1" at="0"></iframe></section>'
        '<section id="clip-track" data-label="clip"><video id="clip" '
        'src="media/clip.mp4#t=0,1" at="0"></video></section></body></html>')
    css = (
        '/* url("../img/comment.png") */\n'
        '.x{content:"url(../img/string.png)";'
        'background:url("../img/css-bg.png")}')
    js = (
        '// import "./fake.js";\n'
        'const fake = "import \'./fake.js\'";\n'
        'import "./helper.js";\n')
    scene = (
        '<html><head><link rel="stylesheet" href="../css/main.css">'
        "<style>.bg{background-image:image-set('../img/bg1.png' 1x)}"
        ".bg2{background-image:-webkit-image-set(url('../img/bg2.png') 2x)}"
        '</style></head><body>'
        '<img src="../img/base.png" '
        'srcset="../img/small.png 1x, ../img/large.png 2x">'
        '<object data="../obj/figure.svg"></object>'
        '<script src="../js/app.js"></script>'
        '<a href="../nav/page.html">navigation</a>'
        '<script>var src = "../img/script.png";</script>'
        '<img src="https://cdn.example.com/remote.png">'
        '<img src="data:image/png;base64,AAAA"></body></html>')
    files = {
        "scenes/a.html": scene.encode(),
        "css/main.css": css.encode(),
        "js/app.js": js.encode(),
        "js/helper.js": b"export const ok = true;",
        "js/fake.js": b"should not be pulled",
        "img/base.png": b"base",
        "img/small.png": b"small",
        "img/large.png": b"large",
        "img/bg1.png": b"bg1",
        "img/bg2.png": b"bg2",
        "img/css-bg.png": b"cssbg",
        "img/comment.png": b"comment fake",
        "img/string.png": b"string fake",
        "obj/figure.svg": b"<svg/>",
        "media/clip.mp4": b"clip",
    }
    write("film.html", film.encode())
    for rel, data in files.items():
        write(rel, data)

    # The snapshot must use the same discovery as the canonical module.
    assert [r.value for r in refs.discover_references(
        "css/main.css", css)] == ["../img/css-bg.png"]
    assert [r.value for r in refs.discover_references(
        "js/app.js", js)] == ["./helper.js"]
    assert "../img/comment.png" not in {
        r.value for r in refs.discover_references("scenes/a.html", scene)}
    assert "../img/string.png" not in {
        r.value for r in refs.discover_references("scenes/a.html", scene)}

    live = SceneResourceSnapshot("p1", tmp_path / "live-snapshot").build(
        ["film.html"])
    live_local = set(live.entries)
    expected = {
        "css/main.css", "film.html", "img/base.png", "img/bg1.png",
        "img/bg2.png", "img/css-bg.png", "img/large.png", "img/small.png",
        "js/app.js", "js/helper.js", "media/clip.mp4", "obj/figure.svg",
        "scenes/a.html",
    }
    assert live_local == expected
    assert "nav/page.html" not in live_local
    assert "img/script.png" not in live_local
    assert "img/comment.png" not in live_local
    assert "img/string.png" not in live_local
    assert "js/fake.js" not in live_local
    assert "https://cdn.example.com/remote.png" not in live_local


def test_classifier_rejects_malformed_and_nested_encoded_escapes():
    assert refs.asset_url("http://[", "p1", "scenes/a.html", "/media") is None
    assert refs.classify_reference(
        "http://[", "p1", "scenes/a.html", "/media") == ("unresolved", "http://[")
    for value in (
        "%255C..%255Csecret.png",
        "%252E%252E%252F%252E%252E%252Fetc%252Fpasswd",
        "%2543%253A/Windows/win.ini",
        "%252E%252E%252Fx.png",
    ):
        result = refs.classify_reference(
            value, "p1", "scenes/a.html", "/media")
        assert result is not None and result[0] != "local", (value, result)


# ------------------------------------------ Batch III shared source identity


def test_source_key_separates_query_fragment_before_percent_decoding():
    assert refs.source_key("img/a.png?v=2#t=0,1") == "img/a.png"
    assert refs.source_key("img/a.png#t=0,1") == "img/a.png"
    assert refs.source_key("img/a.png?v=2") == "img/a.png"
    assert refs.source_key("img/a%3Fb.png?v=2#x") == "img/a?b.png"
    assert refs.source_key("img/a%23b.png") == "img/a#b.png"
    assert refs.source_key("img/my%20photo.png?v=1") == "img/my photo.png"
    assert refs.source_key("./img/a.png") == "img/a.png"
    assert refs.source_key("scenes/../img/a.png") == "img/a.png"
    assert refs.source_key("?v=1") == ""
    assert refs.source_key("#frag") == ""
    # Literal decoded question mark/hash filenames stay filename bytes for
    # classification; raw URL delimiters are still stripped first.
    assert refs.classify_reference(
        "img/a%3Fb.png?v=2", "p1", "scenes/a.html", "/media") == (
        "local", "scenes/img/a?b.png")
    assert refs.classify_reference(
        "img/a%23b.png#frag", "p1", "scenes/a.html", "/media") == (
        "local", "scenes/img/a#b.png")


def test_resource_snapshot_path_for_folds_query_and_fragment(tmp_path, monkeypatch):
    from video_director.film_resource_snapshot import SceneResourceSnapshot

    storage = tmp_path / "storage"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    root = storage / "p1"
    (root / "img").mkdir(parents=True)
    (root / "img" / "a.png").write_bytes(b"a-bytes")
    (root / "img" / "my photo.png").write_bytes(b"space-bytes")
    snapshot = SceneResourceSnapshot("p1", tmp_path / "snapshot").build(
        ["img/a.png?v=1#t=0,1", "img/my%20photo.png"])
    assert set(snapshot.entries) == {"img/a.png", "img/my photo.png"}
    assert snapshot.path_for("img/a.png") == snapshot.path_for("img/a.png?v=2#t=0,1")
    assert snapshot.path_for("img/a.png") == snapshot.path_for("img/a.png#frag")
    assert snapshot.path_for("img/my%20photo.png") == snapshot.path_for("img/my photo.png")
    assert snapshot.path_for("img/my%20photo.png?v=3") == snapshot.path_for(
        "img/my photo.png")


def test_resource_snapshot_discover_errors_do_not_echo_unsafe_targets(tmp_path):
    from video_director.film_resource_snapshot import (
        ResourceSnapshotError,
        SceneResourceSnapshot,
    )

    snapshot = SceneResourceSnapshot("p1", tmp_path / "snapshot")
    cases = [
        (r'<img src="C:\secret\drive.png">', "drive.png"),
        (r'<img src="\\server\share\unc.png">', "unc.png"),
        ('<img src="file:///etc/passwd">', "passwd"),
        ('<img src="%2e%2e/%2e%2e/encoded-secret.png">', "encoded-secret.png"),
        ('<a href="#">', None),
    ]
    for html_text, secret in cases:
        if secret is None:
            continue
        with pytest.raises(ResourceSnapshotError) as info:
            snapshot._discover("scenes/a.html", html_text)
        surfaces = (str(info.value), repr(info.value))
        assert any(code in str(info.value) for code in (
            "UNSAFE_REFERENCE", "UNRESOLVABLE_REFERENCE"))
        for text in surfaces:
            assert secret not in text
            assert "C:\\" not in text
            assert "\\\\server" not in text
            assert "file://" not in text


# --------------------------------------- Inline modules and import maps


def test_html_inline_module_discovers_static_dynamic_and_literal_url():
    source = (
        '<html><head></head><body>'
        '<script type="module">\n'
        'import def from "./mods/static.js";\n'
        'export { x } from "./mods/reexport.js";\n'
        'const a = await import("./mods/dynamic.js");\n'
        'const b = await import("./mods/data.json", { with: { type: "json" } });\n'
        'const asset = new URL("./img/asset.png", import.meta.url);\n'
        '</script></body></html>')
    discovery = refs.discover_html(source, "scenes/a.html")
    assert [(reference.value, reference.kind) for reference in discovery.references] == [
        ("./mods/static.js", "js_import"),
        ("./mods/reexport.js", "js_import"),
        ("./mods/dynamic.js", "js_import"),
        ("./mods/data.json", "js_import"),
        ("./img/asset.png", "js_import"),
    ]
    assert all(reference.page_src == "scenes/a.html"
               for reference in discovery.references)
    assert discovery.diagnostics == ()
    # Inline module references resolve relative to the HTML page location.
    assert refs.resolve_local_reference(
        discovery.references[0].value, "p1", "scenes/a.html", "/media"
    ) == "scenes/mods/static.js"


def test_html_inline_module_computed_forms_diagnose_without_static_refs():
    source = (
        '<script type="module">\n'
        'const a = await import(modulePath);\n'
        'const b = await import(`./mods/${name}.js`);\n'
        'const c = await import("./mods/" + name + ".js");\n'
        'const d = new URL(path, import.meta.url);\n'
        'const e = new URL("./mods/" + name, import.meta.url);\n'
        'const f = new URL(`./mods/${name}.js`, import.meta.url);\n'
        '</script>')
    discovery = refs.discover_html(source, "scenes/a.html")
    assert discovery.references == ()
    reasons = {diagnostic.reason for diagnostic in discovery.diagnostics}
    assert reasons == {
        "DYNAMIC_IMPORT_COMPUTED",
        "DYNAMIC_IMPORT_TEMPLATE",
        "DYNAMIC_IMPORT_CONCATENATION",
        "COMPUTED_URL",
        "COMPUTED_URL_CONCATENATION",
        "COMPUTED_URL_TEMPLATE",
    }
    for diagnostic in discovery.diagnostics:
        assert diagnostic.page_src == "scenes/a.html"
        assert diagnostic.kind in {"js_computed_import", "js_computed_url"}
        assert diagnostic.location.startswith("script.module:")
        assert "modulePath" not in diagnostic.location
        assert "name" not in diagnostic.location
        assert len(diagnostic.location) < 80


def test_html_script_text_false_positives_are_not_dependencies():
    source = (
        '<script>import "./classic.js"; var x = "../classic-img.png";</script>'
        '<script type="module">\n'
        '// import "./line-comment.js";\n'
        '/* import "./block-comment.js"; */\n'
        'const s = "import \'./string.js\'";\n'
        'const t = `import "./template-text.js"; ${name}`;\n'
        'const re = /import "fake-regex.js"/;\n'
        'import "./real.js";\n'
        '</script>'
        '<script type="module">'
        'const html = "<img src=\'../fake-html.png\'>";'
        '</script>')
    discovery = refs.discover_html(source, "scenes/a.html")
    assert [reference.value for reference in discovery.references] == ["./real.js"]
    assert discovery.diagnostics == ()
    # rewrite_html leaves script text untouched (no JS rewriting claim).
    rewritten = refs.rewrite_html(source, "p1", "scenes/a.html", "/media")
    assert rewritten == source


def test_html_importmap_discovers_mapping_values_not_keys_or_prefix_targets():
    source = (
        '<script type="importmap">'
        '{"imports": {'
        '"lib": "./vendor/lib.js", "/root": "/root/mod.js", "@app/": "./js/"},'
        '"scopes": {'
        '"./app/": {"lib": "./vendor/scoped-lib.js", "@app/": "./scoped/"},'
        '"https://cdn.example/": {"dep": "./dep.js"}},'
        '"integrity": {"lib": "sha256-abc"}}'
        '</script>')
    discovery = refs.discover_html(source, "scenes/a.html")
    assert [(reference.value, reference.kind, reference.attribute)
            for reference in discovery.references] == [
        ("./vendor/lib.js", "importmap_import", "imports"),
        ("/root/mod.js", "importmap_import", "imports"),
        ("./vendor/scoped-lib.js", "importmap_scope", "scopes"),
        ("./dep.js", "importmap_scope", "scopes"),
    ]
    values = {reference.value for reference in discovery.references}
    assert "lib" not in values and "@app/" not in values and "/root" not in values
    assert "./js/" not in values and "./scoped/" not in values
    assert all(reference.page_src == "scenes/a.html"
               for reference in discovery.references)
    assert discovery.diagnostics == ()
    # Root-relative targets resolve from the project root.
    assert refs.classify_reference(
        "/root/mod.js", "p1", "scenes/a.html", "/media") == ("local", "root/mod.js")


def test_html_importmap_resolves_bare_specifiers_when_mapping_available():
    source = (
        '<script type="importmap">'
        '{"imports": {"lib": "./vendor/lib.js", "@app/": "./js/"}}'
        '</script>'
        '<script type="module">'
        'import "lib"; import "@app/main.js"; import "unmapped";'
        '</script>')
    discovery = refs.discover_html(source, "scenes/a.html")
    values = [reference.value for reference in discovery.references]
    assert values == ["./vendor/lib.js", "./js/main.js"]
    assert "lib" not in values and "@app/main.js" not in values
    assert [diagnostic.reason for diagnostic in discovery.diagnostics] == [
        "BARE_IMPORT_SPECIFIER"]
    assert discovery.diagnostics[0].specifier == "unmapped"
    assert discovery.diagnostics[0].kind == "js_bare_import"


@pytest.mark.parametrize(("payload", "reason"), [
    ("{not-json", "IMPORTMAP_JSON_INVALID"),
    ("[]", "IMPORTMAP_STRUCTURE_INVALID"),
    ('{"imports": []}', "IMPORTMAP_IMPORTS_INVALID"),
    ('{"imports": {"lib": 1}}', "IMPORTMAP_TARGET_INVALID"),
    ('{"imports": {"lib": ""}}', "IMPORTMAP_TARGET_INVALID"),
    ('{"scopes": []}', "IMPORTMAP_SCOPES_INVALID"),
    ('{"scopes": {"./app/": []}}', "IMPORTMAP_SCOPE_INVALID"),
    ('{"scopes": {"": {"lib": "./x.js"}}}', "IMPORTMAP_SCOPE_PREFIX_INVALID"),
    ('{"unknown": {}}', "IMPORTMAP_UNSUPPORTED_KEY"),
    ('{"imports": {"@app/": "./js/main.js"}}', "IMPORTMAP_PREFIX_TARGET_INVALID"),
    ('{"imports": {"lib": "./js/"}}', "IMPORTMAP_PREFIX_TARGET_INVALID"),
    ('{"imports": {}, "integrity": []}', "IMPORTMAP_INTEGRITY_INVALID"),
])
def test_html_importmap_malformed_structures_emit_diagnostics(payload, reason):
    source = f'<script type="importmap">{payload}</script>'
    discovery = refs.discover_html(source, "scenes/a.html")
    assert [diagnostic.reason for diagnostic in discovery.diagnostics] == [reason]
    assert discovery.references == ()
    diagnostic = discovery.diagnostics[0]
    assert diagnostic.kind == "importmap"
    assert diagnostic.location.startswith("script.importmap:")
    assert len(diagnostic.location) < 120


def test_html_importmap_with_src_is_diagnosed_not_silently_skipped():
    source = '<script type="importmap" src="../maps/imports.json"></script>'
    discovery = refs.discover_html(source, "scenes/a.html")
    assert [reference.value for reference in discovery.references] == [
        "../maps/imports.json"]
    assert [diagnostic.reason for diagnostic in discovery.diagnostics] == [
        "IMPORTMAP_EXTERNAL_SRC_UNSUPPORTED"]


def test_js_literal_computed_and_bare_boundaries():
    source = (
        'import "./static.js";\n'
        'import("./dynamic.js");\n'
        'import("./attrs.json", { with: { type: "json" } });\n'
        'import(modulePath);\n'
        'import(`./mods/${name}.js`);\n'
        'import("./mods/" + name + ".js");\n'
        'import("react");\n'
        'export { x } from "./reexport.js";\n'
        'new URL("./asset.png", import.meta.url);\n'
        'new URL("./mods/" + name, import.meta.url);\n'
        'new URL(`./mods/${name}.png`, import.meta.url);\n'
        'new URL(path, import.meta.url);\n'
        '// import("./line.js");\n'
        '/* import "./block.js"; */\n'
        'const s = "import \'./string.js\'";\n'
        'const t = `import "./template-fake.js"`;\n'
    )
    details = refs.discover_js_details(source, "js/app.js")
    assert [reference.value for reference in details.references] == [
        "./static.js", "./dynamic.js", "./attrs.json", "./reexport.js",
        "./asset.png",
    ]
    assert [diagnostic.reason for diagnostic in details.diagnostics] == [
        "DYNAMIC_IMPORT_COMPUTED",
        "DYNAMIC_IMPORT_TEMPLATE",
        "DYNAMIC_IMPORT_CONCATENATION",
        "BARE_IMPORT_SPECIFIER",
        "COMPUTED_URL_CONCATENATION",
        "COMPUTED_URL_TEMPLATE",
        "COMPUTED_URL",
    ]
    assert details.diagnostics[3].specifier == "react"
    assert all(diagnostic.location and len(diagnostic.location) < 80
               for diagnostic in details.diagnostics)
    assert all("modulePath" not in diagnostic.location
               for diagnostic in details.diagnostics)


def test_resource_snapshot_discovers_inline_module_and_importmap_dependencies(
        tmp_path, monkeypatch):
    from video_director.film_resource_snapshot import SceneResourceSnapshot

    storage = tmp_path / "storage"
    monkeypatch.setenv("VIDEO_DIRECTOR_STORAGE_ROOT", str(storage))
    root = storage / "p-inline"
    root.mkdir(parents=True)

    film = (
        '<!doctype html><html><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=160,height=90"></head><body>'
        '<section id="scene" data-label="scene">'
        '<iframe id="scene-frame" src="scenes/a.html#t=0,1" at="0"></iframe>'
        '</section></body></html>')
    scene = (
        '<html><head>'
        '<script type="importmap">'
        '{"imports": {"lib": "./mods/lib.js", "@app/": "./mods/"}}'
        '</script></head><body>'
        '<script type="module">'
        'import "lib"; import "@app/main.js"; import "./mods/extra.js";'
        '</script></body></html>')
    files = {
        "film.html": film.encode(),
        "scenes/a.html": scene.encode(),
        "scenes/mods/lib.js": b"export const lib = 1;",
        "scenes/mods/main.js": b"import './helper.js';",
        "scenes/mods/helper.js": b"export const helper = 1;",
        "scenes/mods/extra.js": b"export const extra = 1;",
    }
    for rel, data in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    snapshot = SceneResourceSnapshot("p-inline", tmp_path / "live-snapshot").build(
        ["film.html"])
    assert {
        "film.html", "scenes/a.html", "scenes/mods/lib.js",
        "scenes/mods/main.js", "scenes/mods/helper.js", "scenes/mods/extra.js",
    } <= set(snapshot.entries)
    # No fake node for the directory-prefix mapping target or bare specifiers.
    assert not any(entry.endswith("/") for entry in snapshot.entries)
    assert "scenes/lib" not in snapshot.entries


# ------------------------------------------------------------ D-1 JS streaming


def test_js_large_streaming_discovery_is_bounded_memory_and_correct():
    unit = "var a=1,b=2;function f(a){return a+1}"
    source = (
        unit * ((1536 * 1024) // len(unit))
        + "import './static.js';\n"
        + "import { a as b } from './named.js';\n"
        + "export * from './star.js';\n"
        + "const m = import('./dynamic.js');\n"
        + "const u = new URL('./img.png', import.meta.url);\n"
        + 'import("bare-pkg");\n'
    )
    assert len(source) >= 1024 * 1024

    tracemalloc.start()
    try:
        details = refs.discover_js_details(source, "js/large.js")
        _current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    # Streaming discovery must not materialize the full token list: the old
    # list-based tokenizer peaked at ~90x the source size on this fixture.
    assert peak < 16 * 1024 * 1024
    assert [r.value for r in details.references] == [
        "./static.js", "./named.js", "./star.js", "./dynamic.js", "./img.png"]
    assert all(r.kind == "js_import" and r.page_src == "js/large.js"
               for r in details.references)
    assert [d.reason for d in details.diagnostics] == ["BARE_IMPORT_SPECIFIER"]
    assert details.diagnostics[0].specifier == "bare-pkg"
    index = source.index('import("bare-pkg")')
    line = source.count("\n", 0, index) + 1
    column = index - source.rfind("\n", 0, index)
    assert details.diagnostics[0].location == f"{line}:{column}"


def test_js_token_stream_preserves_token_kinds_values_and_offsets():
    source = (
        "const \u00e9 = 'a\\\r\nb';\n"
        "let r = a++ / 2 / b;\n"
        "let q = /x[/]y/g;\n"
        "const t = `p $5 ${x ? `in ${y}` : 'z'}`;\n"
        "const n = .5e; const m = 12abc.def;\n"
        "obj.import('./prop.js');\n"
        "export { y } from './re.js';\n"
        'const bad = "tail\\'
    )
    tokens = refs._js_tokens(source)
    tuples = [(t.kind, t.value, t.start, t.end) for t in tokens]
    assert ("ident", "\u00e9", source.index("\u00e9"),
            source.index("\u00e9") + 1) in tuples
    assert any(kind == "string" and value == "a\\\r\nb" and
               source[start:end].startswith("'a\\\r\nb'")
               for kind, value, start, end in tuples)
    assert ("regex", "/x[/]y/g", source.index("/x[/]y/g"),
            source.index("/x[/]y/g") + len("/x[/]y/g")) in tuples
    assert ("template", "`p $5 ${x ? `in ${y}` : 'z'}`",
            source.index("`p $5"), source.index("`p $5") + len(
                "`p $5 ${x ? `in ${y}` : 'z'}`")) in tuples
    assert ("punct", "/", source.index("a++ /") + 4,
            source.index("a++ /") + 5) in tuples
    assert any(kind == "number" and value == ".5e"
               for kind, value, _start, _end in tuples)
    assert any(kind == "number" and value == "12abc.def"
               for kind, value, _start, _end in tuples)
    assert tuples[-1] == ("bad_string", "tail",
                          source.index('"tail'), len(source))

    expected_idents = []
    for position, token in enumerate(tokens):
        after_dot = (
            position > 0 and tokens[position - 1].kind == "punct"
            and tokens[position - 1].value == ".")
        if token.kind == "ident" and not after_dot:
            expected_idents.append((token.value, token.start, token.end))
    streamed = refs._js_token_stream(source, idents_only=True)
    assert [(t.value, t.start, t.end) for t in streamed] == expected_idents
    assert "import" not in [value for value, _s, _e in expected_idents]
    details = refs.discover_js_details(source, "js/edge.js")
    assert [r.value for r in details.references] == ["./re.js"]
    assert details.diagnostics == ()


def test_js_huge_string_literals_stream_without_regex_backtracking_state():
    body = "x" * (2 * 1024 * 1024)
    source = (
        'const closed = "' + body + '";\n'
        "const escaped = '" + "\\'" * (128 * 1024) + "';\n"
        "const open = '" + body + "\n"
        "import './ok.js';\n"
    )

    tracemalloc.start()
    try:
        details = refs.discover_js_details(source, "js/huge-string.js")
        _current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    # The old alternation regex held backtracking state per repeated char:
    # a multi-megabyte literal peaked at ~150x its size (~300MB here).
    assert peak < 4 * 1024 * 1024
    assert [r.value for r in details.references] == ["./ok.js"]
    assert details.diagnostics == ()


def test_js_unicode_identifiers_preserve_token_and_discovery_grammar():
    source = (
        "const \u53d8\u91cf = 1;\n"
        "const caf\u00e9 = 2;\n"
        "const \u0661 = 3;\n"
        "const \u00e9\u00a9 = 4;\n"
        "const \u0301x = 5;\n"
        "import\u00e9('./fake-unicode.js');\n"
        "obj.import('./property.js');\n"
        "obj.\u5bfc\u5165('./property-unicode.js');\n"
        "import './real.js';\n"
    )
    tokens = refs._js_tokens(source)
    tuples = [(token.kind, token.value, token.start, token.end)
              for token in tokens]
    for value in ("\u53d8\u91cf", "caf\u00e9", "\u0661", "\u00e9\u00a9",
                  "\u0301x", "import\u00e9", "\u5bfc\u5165"):
        start = source.index(value)
        assert ("ident", value, start, start + len(value)) in tuples
    # `importé` is a single identifier, not the `import` keyword; property
    # names after `.` are skipped; Unicode identifiers keep their full extent.
    expected_idents = []
    for position, token in enumerate(tokens):
        after_dot = (
            position > 0 and tokens[position - 1].kind == "punct"
            and tokens[position - 1].value == ".")
        if token.kind == "ident" and not after_dot:
            expected_idents.append((token.value, token.start, token.end))
    streamed = refs._js_token_stream(source, idents_only=True)
    assert [(t.value, t.start, t.end) for t in streamed] == expected_idents
    details = refs.discover_js_details(source, "js/unicode.js")
    assert [r.value for r in details.references] == ["./real.js"]
    assert details.diagnostics == ()


def test_js_string_boundaries_unterminated_cr_lf_and_dense_escapes():
    escaped_body = "\\'" * 1024
    source = (
        'const a = "x\\\r\ny";\n'
        'const b = "unterminated\n'
        "const c = 'unterminated\r"
        'const d = "a\\\\";\n'
        "const e = '" + escaped_body + "';\n"
        "import './after.js';\n"
    )
    tokens = refs._js_tokens(source)
    strings = [(token.kind, token.value, token.start, token.end)
               for token in tokens if token.kind in {"string", "bad_string"}]
    assert [(kind, value) for kind, value, _s, _e in strings] == [
        ("string", "x\\\r\ny"),
        ("bad_string", "unterminated"),
        ("bad_string", "unterminated"),
        ("string", "a\\\\"),
        ("string", escaped_body),
        ("string", "./after.js"),
    ]
    for kind, _value, _start, end in strings:
        if kind == "bad_string":
            # An unescaped CR/LF terminates an unterminated string at the
            # break itself; the break is left for the next token line.
            assert source[end] in "\r\n"
    details = refs.discover_js_details(source, "js/strings.js")
    assert [r.value for r in details.references] == ["./after.js"]
    assert details.diagnostics == ()
