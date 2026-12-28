"""get-page --text: nothing on the page may change meaning or vanish unnoticed."""
import time
import unittest
from unittest.mock import patch

from bailey._http import ApiError
from bailey.confluence import Confluence


def _read(storage, **page):
    reply = {"id": "1", "title": "T", "status": "current", "version": {"number": 1},
             "body": {"storage": {"value": storage}}, **page}
    with patch("bailey._http.request", return_value=reply):
        return Confluence("https://wiki.example.com", bearer="t").page_text("1")


def _macro(name, body="", **params):
    params = "".join(f'<ac:parameter ac:name="{k}">{v}</ac:parameter>'
                     for k, v in params.items())
    return (f'<ac:structured-macro ac:name="{name}">{params}{body}'
            "</ac:structured-macro>")


def _rich(body):
    return f"<ac:rich-text-body>{body}</ac:rich-text-body>"


def _code(code):
    return f"<ac:plain-text-body><![CDATA[{code}]]></ac:plain-text-body>"


def _row(*cells, tag="td"):
    return "<tr>" + "".join(f"<{tag}>{c}</{tag}>" for c in cells) + "</tr>"


class TextCase(unittest.TestCase):
    def check(self, cases):
        """Each case: storage -> text, with nothing left out."""
        for storage, text in cases.items():
            with self.subTest(storage=storage):
                reply = _read(storage)
                self.assertEqual(reply["text"], text)
                self.assertNotIn("warnings", reply)


class TestProse(TextCase):
    def test_struck_out_text_is_marked(self):
        self.check({
            "<p>Run <del>drop database</del> <s>rm -rf</s> backup</p>":
                "Run ~~drop database~~ ~~rm -rf~~ backup",
            '<p><span style="text-decoration: line-through;">old</span> '
            '<span style="color: red;">new</span></p>': "~~old~~ new",
            # Every line is marked, not only the first and last.
            "<p><del>one<br />two</del> three</p>": "~~one~~\n~~two~~ three",
            '<p><del>see <a href="https://x.example/">this</a></del></p>':
                "~~see this (https://x.example/)~~"})

    def test_numbers_dates_and_symbols(self):
        self.check({
            "<p>10<sup>6</sup> rows</p>": "10^6 rows",
            '<p>Freeze ends <time datetime="2027-01-05" /> at noon</p>':
                "Freeze ends 2027-01-05 at noon",
            '<p><ac:emoticon ac:name="cross" ac:emoji-fallback="❌" /> prod '
            '<ac:emoticon ac:name="tick" /> dev</p>': "❌ prod :tick: dev",
            # Confluence stores some emoji as an escape, spelled out.
            '<p><ac:emoticon ac:name="x" ac:emoji-fallback="\\uD83E\\uDD45" /> Goals</p>':
                "\U0001F945 Goals",
            # A no-break space inside a command would break it.
            "<p>kubectl&nbsp;get   pods\n now</p>": "kubectl get pods now"})

    def test_headings_and_lists(self):
        self.check({
            "<h1>Title</h1><h2>Part</h2><p>x</p>": "# Title\n## Part\nx",
            "<ol><li>stop</li><li><p>copy</p><ul><li>a</li><li>b</li></ul></li>"
            "<li>start</li></ol><p>end</p>":
                "1. stop\n2. copy\n  - a\n  - b\n3. start\nend",
            '<ol start="4"><li>four</li></ol>': "4. four"})

    def test_task_list(self):
        def task(status, body):
            return (f"<ac:task><ac:task-id>7</ac:task-id><ac:task-status>{status}"
                    f"</ac:task-status><ac:task-body>{body}</ac:task-body></ac:task>")
        self.check({"<ac:task-list>" + task("complete", "<span>Back up</span>")
                    + task("incomplete", "Drain node") + "</ac:task-list>":
                    "[x] Back up\n[ ] Drain node"})

    def test_links(self):
        page = '<ri:page ri:content-title="DR plan" />'
        self.check({
            '<p><a href="https://g.example/1">the dashboard</a></p>':
                "the dashboard (https://g.example/1)",
            '<p><a href="https://g.example/1">https://g.example/1</a></p>':
                "https://g.example/1",
            f"<p>See <ac:link>{page}</ac:link> first</p>": "See [page: DR plan] first",
            f"<p>See <ac:link>{page}<ac:plain-text-link-body><![CDATA[R&D]]>"
            "</ac:plain-text-link-body></ac:link>.</p>": "See R&D [page: DR plan].",
            f"<p><ac:link>{page}<ac:link-body>DR plan</ac:link-body></ac:link></p>":
                "[page: DR plan]",
            '<p>Owner: <ac:link><ri:user ri:account-id="5b10" /></ac:link></p>':
                "Owner: [user: 5b10]",
            '<p><ac:link><ri:attachment ri:filename="a.pdf" /></ac:link></p>':
                "[attachment: a.pdf]"})


class TestTables(TextCase):
    def test_cells_stay_apart(self):
        self.check({
            "<table><tbody>" + _row("Host", "Port", tag="th")
            + _row("10.0.0.1", "5432") + "</tbody></table>":
                "Host\tPort\n10.0.0.1\t5432",
            "<table>" + _row("<p>prod</p>", "<p />", "<p>yes</p>") + "</table>":
                "prod\t\tyes",
            "<table>" + _row("", "", "last") + _row("", "", "") + "</table>":
                "\t\tlast"})

    def test_cell_with_several_lines_stays_on_its_row(self):
        cell = "<p>one</p><p>ps | grep x</p>"
        self.check({"<table>" + _row(cell, "b") + "</table><p>end</p>":
                    "one<br>ps | grep x\tb\nend"})

    def test_merged_cells_do_not_shift_the_columns(self):
        self.check({
            '<table><tr><td rowspan="2">prod</td><td>a</td></tr><tr><td>b</td></tr>'
            "<tr><td>dev</td><td>c</td></tr></table>": "prod\ta\nprod\tb\ndev\tc",
            '<table><tr><td colspan="2">both</td><td>x</td></tr></table>':
                "both\tboth\tx"})

    def test_table_in_a_cell(self):
        inner = "<table>" + _row("a", "b") + _row("c", "d") + "</table>"
        self.check({"<table>" + _row(inner, "e") + "</table>":
                    "a    b<br>c    d\te"})


class TestMacros(TextCase):
    def test_code_keeps_its_layout(self):
        code = "if a[b[0] ]>1 && x < 2:\n    print('<p>&amp;</p>')\n\n\tdone()"
        self.check({
            f"<p>Run  </p>{_macro('code', _code(code), language='py')}<p> stop</p>":
                f"Run\n{code}\nstop",
            _macro("code", _code("make"), title="deploy.sh", linenumbers="true"):
                "deploy.sh:\nmake",
            _macro("noformat", _code("one")) + _macro("code", _code("two")):
                "one\ntwo",
            # Confluence splits "]]>" over two sections; "<![CDATA[" needs no escape.
            _macro("code", _code("a <![CDATA[ b ]]]]><![CDATA[> c")):
                "a <![CDATA[ b ]]> c",
            "<pre>a:\n  b: 1<br />c:   2</pre>": "a:\n  b: 1\nc:   2",
            f"<ol><li>{_macro('code', _code('  x: 1'))}</li></ol>": "1.\n  x: 1"})

    def test_labels_that_change_the_meaning(self):
        self.check({
            f"<p>State: {_macro('status', colour='Red', title='BLOCKED')} now</p>":
                "State: [BLOCKED] now",
            _macro("warning", _rich("<p>Never on prod</p>")): "[warning]\nNever on prod",
            _macro("info", _rich("<p>x</p>"), title="Note this"):
                "[info] Note this\nx",
            _macro("expand", _rich("<p>x</p>"), title="Rollback"): "Rollback\nx",
            _macro("panel", _rich("<p>x</p>")): "x",
            _macro("expand", _rich("")): "",
            _macro("toc", maxLevel="2") + "<p>x</p>": "x"})

    def test_editor_extension_is_not_doubled(self):
        text = "<p>Decided: go</p>"
        node = ('<ac:adf-node type="panel"><ac:adf-attribute key="panel-type">custom'
                "</ac:adf-attribute>{}</ac:adf-node>")
        content = f"<ac:adf-content>{text}</ac:adf-content>"
        fallback = f"<ac:adf-fallback>{text}</ac:adf-fallback>"
        for inner in (node.format(content) + fallback, node.format("") + fallback):
            self.check({f"<ac:adf-extension>{inner}</ac:adf-extension>": "Decided: go"})


class TestLeftOut(unittest.TestCase):
    """What text cannot show is named in place, and in `warnings`."""

    def test_images_and_dynamic_macros(self):
        page = '<ac:link><ri:page ri:content-title="Steps" /></ac:link>'
        reply = _read(
            '<p>Net: <ac:image ac:alt="diagram"><ri:attachment ri:filename="net.png" />'
            "</ac:image></p>" + _macro("include").replace(
                "></ac:s", f'><ac:parameter ac:name="">{page}</ac:parameter></ac:s')
            + f"<p>{_macro('jira', key='OPS-1')}</p>" + _macro("children"))
        self.assertEqual(reply["text"], "Net: [image: net.png, diagram]\n"
                         "[include: [page: Steps]]\n[jira: OPS-1]\n[children]")
        (warning,) = reply["warnings"]
        for name in ("1 image", "include", "jira", "children"):
            self.assertIn(name, warning)

    def test_template_hint_is_not_page_text(self):
        # Readers never see it, so an agent must not take it for content.
        self.assertEqual(_read("<p>a<ac:placeholder>type here</ac:placeholder></p>")
                         ["text"], "a")

    def test_page_status(self):
        self.assertEqual(_read("<p>x</p>")["status"], "current")
        reply = _read("<p>x</p>", status="archived")
        self.assertEqual(reply["status"], "archived")
        self.assertIn("archived", reply["warnings"][0])

    def test_reply_without_a_body_is_not_an_empty_page(self):
        self.assertEqual(_read("")["text"], "")
        for body in ({}, {"storage": {}}, {"storage": {"value": None}}, None):
            with self.subTest(body=body), self.assertRaises(ApiError):
                _read("", body=body)


class TestHostilePage(unittest.TestCase):
    """Broken or huge markup ends quickly, and never raises."""

    def test_broken_markup(self):
        for storage in ("</td></p></ac:link>", "<table><tr><td>a", "<td>a</td>b",
                        "<ac:link><p>a</ac:link>b</p>", "<li>a", "<![CDATA[a", "a < b",
                        '<td rowspan="x" colspan="-3">a</td>', "<ri:page /><time />",
                        "</ol></ul><ol><li>a</li></ol>", "<ac:parameter>a"):
            with self.subTest(storage=storage):
                self.assertIsInstance(_read(storage)["text"], str)

    def test_time_and_size(self):
        n = 20_000
        wide = "<tr>" + '<td rowspan="9999" colspan="9999">a</td>' * n + "</tr>"
        for name, storage in {
                "nested cells": "<table><tr><td>" * n + "x" * n,
                "unmatched ends": "<td>" * n + "</pre>" * n,
                "nested lists": "<ul><li>a" * n,
                "nested macros": '<ac:structured-macro ac:name="info">a' * n,
                "spans": f"<table>{wide}{'<tr><td>b</td></tr>' * n}</table>",
                "strikes": "<del>a" * n + "</del>" * n}.items():
            with self.subTest(name):
                start = time.monotonic()
                self.assertLess(len(_read(storage)["text"]), 50 * len(storage))
                self.assertLess(time.monotonic() - start, 10)


if __name__ == "__main__":
    unittest.main()
