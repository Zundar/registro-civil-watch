"""A single Playwright expression interface for the appointment tab."""

import ast
import base64
from contextlib import contextmanager
import inspect
import json
import re
from urllib.parse import urlsplit


# Read-only inspection, including model-supplied JS, runs in a disposable offline
# document. Keep calendar structure, but omit account chrome, hidden data and scripts.
SNAPSHOT = r"""() => {
 const doc = document.body.cloneNode(true);
 const original = document.body.querySelectorAll('*');
 const copies = doc.querySelectorAll('*');
 const allowed = /^(id|class|role|type|for|name|aria-[\w-]+|data-[\w-]+|disabled|checked|selected|hidden|title|alt|colspan|rowspan|tabindex)$/;
 for (let i=0; i<copies.length; i++) {
   const e = copies[i], src = original[i];
   if (src.matches('script,style,link,meta,base,iframe,object,embed,svg,canvas,nav,header,footer,aside,textarea,input[type=hidden],input[type=password],input[type=email],input[type=tel],[autocomplete], [contenteditable]')) {
     e.remove(); continue;
   }
   for (const a of [...e.attributes]) {
     if (!allowed.test(a.name) || a.value.length>96 || /@|\d{7,}/.test(a.value)) e.removeAttribute(a.name);
   }
   if (src.matches('input, option')) {
     if (src.checked) e.setAttribute('checked','');
     if (src.selected) e.setAttribute('selected','');
     if (/^\d{1,2}:\d{2}$/.test(src.value)) e.setAttribute('value',src.value);
   }
   if (src.matches('a[href]')) e.setAttribute('href','#');
   if (getComputedStyle(src).display === 'none' || getComputedStyle(src).visibility === 'hidden') e.hidden=true;
 }
 const walker = document.createTreeWalker(doc,NodeFilter.SHOW_TEXT);
 while(walker.nextNode()){
   const node=walker.currentNode;
   if (!node.parentElement.closest('form,table,button,a,label,select,[role],[data-date],[data-time],[id*=fecha],[id*=hora],[class*=calendar],[data-booking-summary]')) node.nodeValue='';
   else node.nodeValue=node.nodeValue.replace(/[^\s]+@[^\s]+|\d{7,}/g,'…');
 }
 return doc.innerHTML;
}"""


class InvalidExpression(ValueError):
    pass


# Browser operations with effects on the live tab. All other public DOM queries
# run against the current offline copy. Never pass a path or file to the driver.
INTERACTIONS = frozenset("""
    click dblclick tap check uncheck set_checked select_option press press_sequentially
    hover focus blur scroll_into_view_if_needed select_text drag_to drag_and_drop
    fill clear type dispatch_event wheel move down up insert_text wait_for_timeout
""".split())
UNSAFE = frozenset("""
    context browser request opener video workers expose_binding expose_function
    set_input_files route route_from_har route_web_socket unroute unroute_all
    add_script_tag add_style_tag add_init_script set_content goto go_forward go_back reload
    close pause on once remove_listener remove_locator_handler add_locator_handler
    set_default_timeout set_default_navigation_timeout expect_file_chooser expect_download
    pdf screencast clock webmcp drop
""".split())


def expression(source):
    """Parse a public page call chain with literal arguments. Never eval Python."""
    if not isinstance(source, str) or len(source) > 4096:
        raise InvalidExpression
    tree = ast.parse(source, mode="eval").body
    steps = []
    while isinstance(tree, (ast.Call, ast.Attribute)):
        attr = tree.func if isinstance(tree, ast.Call) else tree
        if not isinstance(attr, ast.Attribute) or attr.attr.startswith("_") or attr.attr in UNSAFE:
            raise InvalidExpression
        args = kwargs = None
        if isinstance(tree, ast.Call):
            try:
                args = [ast.literal_eval(arg) for arg in tree.args]
                kwargs = {kw.arg: ast.literal_eval(kw.value) for kw in tree.keywords}
            except ValueError as exc:
                raise InvalidExpression from exc
            if {None, "path", "force", "no_wait_after"} & kwargs.keys():
                raise InvalidExpression
        steps.append((attr.attr, args, kwargs))
        tree = attr.value
    if not isinstance(tree, ast.Name) or tree.id != "page" or not 1 <= len(steps) <= 10:
        raise InvalidExpression
    steps.reverse()
    if any(name in INTERACTIONS for name, *_ in steps[:-1]):
        raise InvalidExpression
    return steps


def execute(live, view, source):
    from playwright.sync_api import ElementHandle, Keyboard, Locator, Mouse, Page, Touchscreen

    steps = expression(source)
    last = steps[-1][0]
    active = last in INTERACTIONS
    obj = live if active else view
    for index, (name, args, kwargs) in enumerate(steps):
        if not isinstance(obj, (Page, Locator, Keyboard, Touchscreen, Mouse, ElementHandle)):
            raise InvalidExpression
        if active and index < len(steps)-1 and not (
            name.startswith("get_by_") or name in {"locator", "filter", "nth", "first", "last", "keyboard", "mouse", "touchscreen"}
        ):
            raise InvalidExpression
        attr = getattr(obj, name, None)
        if attr is None or (args is None) == callable(attr):
            raise InvalidExpression
        if args is None:
            obj = attr
            continue
        signature = inspect.signature(attr)
        bound = signature.bind(*args, **kwargs)
        if "timeout" in signature.parameters:
            bound.arguments["timeout"] = 4000
        if name == "wait_for_timeout":
            bound.arguments["timeout"] = 500
        if name == "screenshot":
            bound.arguments["type"] = "jpeg"
            bound.arguments["quality"] = 65
        if name == "dispatch_event" and bound.arguments.get("type") in {"submit", "reset"}:
            raise InvalidExpression
        obj = attr(*bound.args, **bound.kwargs)
    if last == "screenshot" and isinstance(obj, bytes):
        return {"image": "data:image/jpeg;base64," + base64.b64encode(obj).decode()}
    return {"result": json.dumps(obj, ensure_ascii=False, default=lambda _: "<Playwright object>")[:5000]}


@contextmanager
def workspace(page):
    """Only calendar data requests may leave the live browser while the model acts."""
    origin = urlsplit(page.url)
    def guard(route):
        request = route.request
        u = urlsplit(request.url)
        if ((u.scheme, u.netloc) == (origin.scheme, origin.netloc)
                and request.resource_type in {"xhr", "fetch"}
                and re.fullmatch(r"/etapas/agenda_sae_api_disponibilidades(?:_[a-z_]+)?", u.path)):
            route.fallback()
        else:
            route.abort()

    isolated = page.context.browser.new_context(offline=True, java_script_enabled=False, service_workers="block")
    try:
        mirror = isolated.new_page()
        mirror.set_default_timeout(4000)
        page.context.route("**/*", guard)
        page.route("**/*", guard)
        try:
            yield mirror
        finally:
            page.unroute("**/*", guard)
            page.context.unroute("**/*", guard)
    finally:
        isolated.close()
