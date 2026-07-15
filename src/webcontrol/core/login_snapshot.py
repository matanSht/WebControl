"""Build a LoginSnapshot: the description of a page that the vault reasons over.

This is a *separate* pass from PageParser, for two reasons.

First, it captures what PageParser discards — `autocomplete`, the `id`, `aria-label`, form
membership, and a CSS path — and `autocomplete` in particular is the single highest-signal
attribute for identifying a login form, because it is the site telling a password manager
what each field is for.

Second, and more importantly, it keeps its own `field_id -> Locator` map instead of using
`session.ref_map`. WebControl regenerates refs on every parse, so a multi-step plan built
against one snapshot could not be safely executed against a later one. Because vault_login
runs as a single atomic action, nothing re-parses underneath it and these ids stay valid
for the life of the plan.

Field *values* are never collected — only `has_value`. The page may already contain a
password, and the vault has no need to see it.
"""

from playwright.async_api import Locator, Page

from webcontrol.models.vault import LoginSnapshot, SnapshotButton, SnapshotField

MAX_FIELDS = 40
MAX_BUTTONS = 20
MAX_TEXT_EXCERPT = 800

# One pass over the DOM. Returns everything the vault needs and nothing it doesn't.
_SNAPSHOT_JS = """
({ maxFields, maxButtons, maxText }) => {
  const cssPath = (el) => {
    const parts = [];
    let node = el;
    while (node && node.nodeType === 1 && parts.length < 6) {
      let part = node.tagName.toLowerCase();
      if (node.id) { parts.unshift(part + '#' + CSS.escape(node.id)); break; }
      const parent = node.parentElement;
      if (parent) {
        const sibs = Array.from(parent.children).filter(c => c.tagName === node.tagName);
        if (sibs.length > 1) part += ':nth-of-type(' + (sibs.indexOf(node) + 1) + ')';
      }
      parts.unshift(part);
      node = node.parentElement;
    }
    return parts.join(' > ');
  };

  const labelOf = (e) => {
    if (e.labels && e.labels.length) return e.labels[0].textContent.trim();
    if (e.id) {
      const l = document.querySelector('label[for="' + CSS.escape(e.id) + '"]');
      if (l) return l.textContent.trim();
    }
    const wrap = e.closest('label');
    return wrap ? wrap.textContent.trim() : '';
  };

  const nearbyText = (e) => {
    const p = e.parentElement;
    if (!p) return '';
    return (p.textContent || '').trim().replace(/\\s+/g, ' ').slice(0, 80);
  };

  const inViewport = (e) => {
    const r = e.getBoundingClientRect();
    return r.top < window.innerHeight && r.bottom > 0 && r.left < window.innerWidth && r.right > 0;
  };

  const visible = (e) => {
    const s = getComputedStyle(e);
    if (s.display === 'none' || s.visibility === 'hidden' || parseFloat(s.opacity) === 0) return false;
    const r = e.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  };

  const forms = Array.from(document.forms);
  const formIndexOf = (e) => {
    const f = e.closest('form');
    return f ? forms.indexOf(f) : null;
  };

  const fields = [];
  const inputs = document.querySelectorAll('input, select, textarea');
  let n = 0;
  for (const e of inputs) {
    if (n >= maxFields) break;
    const type = (e.getAttribute('type') || (e.tagName === 'SELECT' ? 'select' : 'text')).toLowerCase();
    if (type === 'hidden') continue;
    n++;
    fields.push({
      field_id: 'f' + n,
      tag: e.tagName.toLowerCase(),
      type,
      name: e.getAttribute('name') || '',
      id_attr: e.id || '',
      autocomplete: (e.getAttribute('autocomplete') || '').toLowerCase(),
      aria_label: e.getAttribute('aria-label') || '',
      label: labelOf(e),
      placeholder: e.getAttribute('placeholder') || '',
      required: !!e.required,
      visible: visible(e),
      in_viewport: inViewport(e),
      disabled: !!e.disabled,
      form_index: formIndexOf(e),
      has_value: !!(e.value && e.value.length),   // a BOOL. never the value itself.
      nearby_text: nearbyText(e),
      css_path: cssPath(e),
    });
  }

  const buttons = [];
  const btns = document.querySelectorAll(
    'button, input[type=submit], input[type=button], [role=button]'
  );
  let m = 0;
  for (const e of btns) {
    if (m >= maxButtons) break;
    m++;
    buttons.push({
      field_id: 'b' + m,
      tag: e.tagName.toLowerCase(),
      type: (e.getAttribute('type') || '').toLowerCase(),
      text: (e.innerText || e.value || '').trim().slice(0, 80),
      aria_label: e.getAttribute('aria-label') || '',
      form_index: formIndexOf(e),
      visible: visible(e),
      in_viewport: inViewport(e),
      disabled: !!e.disabled,
      css_path: cssPath(e),
    });
  }

  return {
    url: location.href,
    title: document.title || '',
    text_excerpt: (document.body ? document.body.innerText : '').replace(/\\s+/g, ' ').trim().slice(0, maxText),
    fields,
    buttons,
  };
}
"""


async def build_snapshot(page: Page) -> tuple[LoginSnapshot, dict[str, Locator]]:
    """Snapshot the page and return it alongside a local field_id -> Locator map.

    `url` comes from `location.href` in the page itself — the browser's live URL after any
    redirect — not from anything a caller supplied. The vault selects the credential from
    it, so it has to be the browser's own view of where it is.
    """
    raw = await page.evaluate(
        _SNAPSHOT_JS,
        {"maxFields": MAX_FIELDS, "maxButtons": MAX_BUTTONS, "maxText": MAX_TEXT_EXCERPT},
    )

    snapshot = LoginSnapshot(
        url=raw["url"],
        title=raw["title"],
        text_excerpt=raw["text_excerpt"],
        fields=[SnapshotField(**f) for f in raw["fields"]],
        buttons=[SnapshotButton(**b) for b in raw["buttons"]],
    )

    locators: dict[str, Locator] = {}
    for f in snapshot.fields:
        if f.css_path:
            locators[f.field_id] = page.locator(f.css_path).first
    for b in snapshot.buttons:
        if b.css_path:
            locators[b.field_id] = page.locator(b.css_path).first

    return snapshot, locators


async def revalidate_field(locator: Locator, expected_type: str) -> bool:
    """Confirm the element is still what it was when the plan was built.

    Checked immediately before a secret is typed. If a page script (or the agent, via a
    "show password" toggle) has flipped the input to type=text, this returns False and the
    fill is abandoned — typing a password into a visible text field would expose it to
    every subsequent screenshot and DOM read.
    """
    try:
        actual = await locator.evaluate(
            "e => (e.getAttribute('type') || (e.tagName === 'SELECT' ? 'select' : 'text')).toLowerCase()"
        )
    except Exception:
        return False
    return actual == expected_type.lower()
